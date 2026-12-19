"""
BacktestDataHandler — adapter serving the subscription-keyed data surface
==========================================================================

The strategy-read seam is subscription-based: a fetch reads each
``(instrument, datatype, cadence)`` subscription through
``get_data(subscription, start, end)``. The live trader plugs in the broker's
``AlpacaDataHandler``; the backtester plugs in this class, which wraps the
pre-loaded ``df_signals`` / ``df_manage`` DataFrames and returns
``searchsorted``-based prefix views — no copy per bar.

Why a wrapper instead of using the broker data handler directly?
    * The backtester prefetches each declared subscription's window once and
      seeds it here; the per-bar loop consumes an already-resident buffer, so
      it never re-reads the provider or disk cache and never re-parses a
      frame.
    * Returning a ``.iloc[:right]`` view per bar is O(log n) and
      allocation-free.
"""

from __future__ import annotations

import pandas as pd

from quant.core._utils import _trim_incomplete_daily_bar
from quant.data._times import assert_canonical_index, parse_naive_utc
from quant.data.market_data import UnsupportedDatatypeError
from quant.data.subscription import Datatype, Subscription, normalize_bars_frame
from quant.utils.time import DAILY_BAR_INTERVAL, closed_bar_asof


class BacktestDataHandler:
    """Slice pre-loaded backtest DataFrames as if they were live fetches.

    Parameters
    ----------
    df_signals
        Indicator + signal DataFrame at the signal interval.
    df_manage
        Bar DataFrame at the manage interval (used for exit detection on
        the portfolio's open positions).
    signal_interval
        Interval string matching ``strategy.config.INTERVAL``.
    manage_interval
        Interval string matching ``strategy.config.MANAGE_INTERVAL``.

    Subscription buffers: ``seed`` feeds a pre-loaded frame keyed by
    ``(instrument, datatype, cadence)``; ``get_data`` replays from that buffer
    (a ``searchsorted`` window — no re-parse per bar), so the backtester loads
    each declared subscription once and the per-bar loop just consumes it.
    """

    def __init__(
        self,
        df_signals: pd.DataFrame,
        df_manage: pd.DataFrame,
        signal_interval: str,
        manage_interval: str,
    ):
        self._df_signals = df_signals
        self._df_manage = df_manage
        self._signal_interval = signal_interval
        self._manage_interval = manage_interval
        # Subscription-keyed replay buffers ``key -> pre-loaded frame``.
        self._buffers: dict[tuple, pd.DataFrame] = {}

    def seed(self, subscription: Subscription, frame: pd.DataFrame) -> None:
        """Feed a pre-loaded frame under a subscription's key (replayed on reads).

        Callers (``Backtester._prefetch_data``) seed each declared bars
        subscription once; ``get_data`` then serves index windows from the
        buffer with no re-fetch or re-parse per bar.
        """
        if subscription.datatype is not Datatype.BARS:
            raise UnsupportedDatatypeError(
                f"BacktestDataHandler seeds bars buffers only, got {subscription.datatype}"
            )
        self._buffers[subscription.key()] = frame if frame.empty else frame.sort_index()

    def get_data(
        self,
        subscription: Subscription,
        start,
        end,
        *,
        use_cache: bool = True,
        adjustment: str | None = None,
    ) -> pd.DataFrame:
        """Fulfill a typed bars subscription by windowing the pre-loaded frame.

        A ``bars`` subscription for a cadence the backtester pre-loaded maps to
        that frame and is served by index lookup (no re-parse per bar). A
        cadence that was not pre-loaded — or a window outside the loaded range —
        yields an empty stream rather than raising.

        Both *start* and *end* are honoured via ``searchsorted`` so the sliced
        window matches the rolling lookback window the engine requests.
        Intraday cadences are trimmed to the last completed bar (a bar still
        open at *end* is excluded); the daily cadence trims the still-forming
        current bar, so a mid-session cutoff never includes a bar that has not
        yet closed — the same closed-bar rule the live fetch path applies.
        """
        if subscription.datatype is not Datatype.BARS:
            raise UnsupportedDatatypeError(
                f"BacktestDataHandler ships bars only, got {subscription.datatype}"
            )
        df = self._frame_for_subscription(subscription)
        window = self._slice_window(df, start, end, subscription.cadence)
        return normalize_bars_frame(window) if not window.empty else window

    def _frame_for_subscription(self, subscription: Subscription) -> pd.DataFrame:
        """Return the replay buffer for *subscription*, falling back to a frame.

        A seeded buffer wins; otherwise a cadence that matches the pre-loaded
        signal/manage frame is used. An unseeded, unmatched cadence yields an
        empty stream (never raises).
        """
        buffer = self._buffers.get(subscription.key())
        if buffer is not None:
            return buffer
        return self._frame_for_interval(subscription.cadence)

    def _frame_for_interval(self, interval: str) -> pd.DataFrame:
        """Return the pre-loaded frame whose cadence matches *interval* (or empty)."""
        if interval == self._signal_interval:
            return self._df_signals
        if interval == self._manage_interval:
            return self._df_manage
        return pd.DataFrame()

    def _slice_window(
        self, df: pd.DataFrame, start, end, interval: str
    ) -> pd.DataFrame:
        """Return a window view of *df* for ``[start, end]``— no copy per bar.

        For daily intervals trims the incomplete current bar; for intraday
        intervals trims to ``closed_bar_asof(end, interval)`` so fetches never
        include the still-open bar at *end*. An empty *df* short-circuits to an
        empty stream.
        """
        if df.empty:
            return df

        idx_tz = getattr(df.index, "tz", None)

        # Boundary: canonical naive-UTC bounds via ``_times`` (never re-derive
        # tz semantics per call).  When the (daily) preloaded index is tz-aware
        # we only align the bound for the slice — a transient, not a conversion
        # of the data.
        start_t, end_t = parse_naive_utc(start, end)
        if idx_tz is not None:
            start_t = start_t.tz_localize(idx_tz)
            end_t = end_t.tz_localize(idx_tz)

        left = df.index.searchsorted(start_t, side="left")
        right = df.index.searchsorted(end_t, side="right")
        out = df.iloc[left:right]

        if interval == DAILY_BAR_INTERVAL:
            return _trim_incomplete_daily_bar(out, end_t)

        if out.empty:
            return out

        last_closed = closed_bar_asof(end_t, interval)
        if idx_tz is None and last_closed.tz is not None:
            last_closed = last_closed.tz_localize(None)
        elif idx_tz is not None and last_closed.tz is None:
            last_closed = last_closed.tz_localize(idx_tz)
        elif idx_tz is not None and last_closed.tz is not None:
            last_closed = last_closed.tz_convert(idx_tz)

        right_closed = out.index.searchsorted(last_closed, side="right")
        out = out.iloc[:right_closed]
        assert_canonical_index(out, interval=interval)
        return out
