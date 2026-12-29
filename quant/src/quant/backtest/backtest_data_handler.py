"""
BacktestDataHandler — the replay source
=======================================

A strategy's ``fetch`` names its series at the read call, so nothing is declared
up front and nothing is pre-loaded on its behalf. This source therefore loads
**lazily**: the first read of a ``(symbol, kind, cadence)`` asks the injected
loader for the window and keeps it, and every later read is served from that
resident frame with a ``searchsorted`` slice — so the per-bar loop never re-reads
the provider or the disk cache and never re-parses a frame.

A read outside the loaded span widens it: the source asks the loader for the
union of what it holds and what was requested, then serves from the result. That
is what makes lazy loading safe for a strategy whose first fetch is a lookback
window and whose later fetches move forward.

A read with no loader and no resident frame raises — a mis-wired run is a wiring
bug, not a valid read of nothing.

Pulling (``get_data``) is the research read: it answers which bars exist in a
window. Pushing (``feed``) is the decision read: it replays the same resident
frame as one decision frame per settled bar, so a backtest walks the exact bars
a live feed would hand it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from typing import Any

import pandas as pd

from quant.core._utils import _trim_incomplete_daily_bar
from quant.data._frames import replay_frames
from quant.data._times import assert_canonical_index, parse_naive_utc
from quant.data.bars import validate_bars
from quant.utils.time import DAILY_BAR_INTERVAL, closed_bar_asof

#: ``(instrument, kind, cadence, start, end) -> frame`` for the injected provider.
Loader = Callable[[Any, str, str, Any, Any], pd.DataFrame]

#: The series a replay buffer can answer.
_KINDS: tuple[str, ...] = ("bars",)


class BacktestDataHandler:
    """Serve recorded bars from a lazily-loaded, per-read-keyed resident frame.

    ``loader`` is the provider reads are fulfilled from — a cache-backed bars
    source, a broker-backed handler, or a test double. ``frames`` seeds keys in
    advance for a caller that already holds them (a research run over a frame it
    loaded itself); a seeded key needs no loader.
    """

    kinds: tuple[str, ...] = _KINDS

    def __init__(
        self,
        loader: Loader | None = None,
        frames: dict[tuple[str, str, str], pd.DataFrame] | None = None,
        window: tuple[Any, Any] | None = None,
    ) -> None:
        self._loader = loader
        self._frames: dict[tuple[str, str, str], pd.DataFrame] = dict(frames or {})
        # The simulation's time boundary: no read may be served outside it, so a
        # lookback can never reach data the run did not hold. This is the run's
        # window, not a declaration of what the strategy reads — the strategy
        # still names its series per read.
        self._window = window

    # ── the source seam ───────────────────────────────────────────────────
    def get_data(
        self,
        instrument: Any,
        kind: str,
        cadence: str,
        start,
        end,
        *,
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """Fulfill one read, loading and widening the resident frame on a miss.

        Both bounds are honoured via ``searchsorted`` so the slice matches the
        lookback window the caller asked for. An intraday read is trimmed to the
        last completed bar (a bar still open at *end* is excluded) and a daily
        read trims the still-forming current bar, so a mid-session cutoff never
        includes a bar that has not closed — the same closed-bar rule the live
        path applies.
        """
        if kind not in self.kinds:
            raise ValueError(f"BacktestDataHandler serves {self.kinds}, got {kind!r}")
        frame = self._frame_for(instrument, kind, cadence, start, end)
        window = self._slice_window(frame, start, end, cadence)
        return validate_bars(window) if not window.empty else window

    async def feed(
        self,
        instrument: Any,
        kind: str,
        cadence: str,
        *,
        lookback: pd.Timedelta | None = None,
        since: pd.Timestamp | str | None = None,
    ) -> AsyncIterator[tuple[pd.DataFrame, pd.Timestamp]]:
        """Replay the resident frame as one decision item per settled bar.

        Items arrive in ascending time order as ``(frame, stamp)``: ``stamp`` is
        the event's decision instant — the open stamp of the bar whose
        settlement triggered it — and ``frame`` is this handler's closed slice
        of ``[closed - lookback, closed]``, where ``closed`` is
        :func:`quant.utils.time.closed_bar_asof` of that stamp. The frame's
        right edge therefore trails the stamp by the closed-bar rule; it is the
        bars a decision may read, not the instant the decision happens. The
        first frame already carries the trailing window a consumer would
        otherwise warm up with, so it needs no separate history read. ``since``
        bounds the events (bars before it are lookback only); a frame carries
        ``lookback`` of history, or everything from ``since`` when no lookback
        is given. An event that precedes every held bar yields an empty frame,
        which a consumer must not index into. Replay waits on nothing: the run
        window is already loaded.

        A ``kind`` this source cannot answer raises rather than yielding an
        empty series, matching the loud read failure.
        """
        if kind not in self.kinds:
            raise ValueError(f"BacktestDataHandler serves {self.kinds}, got {kind!r}")
        frame = self._feed_frame(
            instrument, kind, cadence, lookback=lookback, since=since
        )
        if not frame.empty:
            frame = validate_bars(frame)
        async for window, stamp in replay_frames(
            frame, cadence, lookback=lookback, since=since
        ):
            yield window, stamp

    def _feed_frame(
        self,
        instrument: Any,
        kind: str,
        cadence: str,
        *,
        lookback: pd.Timedelta | None,
        since: pd.Timestamp | str | None,
    ) -> pd.DataFrame:
        """The resident frame a feed walks, loaded or widened to cover it.

        The run window clamps the request, so a feed can never reach bars the
        simulation did not hold; bars before ``since`` stay as lookback history.
        """
        key = self._key(instrument, kind, cadence)
        resident = self._frames.get(key)
        floor, ceiling = self._window if self._window is not None else (None, None)
        start: Any = None
        if since is not None:
            start = (
                pd.Timestamp(since) - lookback
                if lookback is not None
                else pd.Timestamp(since)
            )
        if start is None:
            if floor is not None:
                start = floor
            elif resident is not None and not resident.empty:
                start = resident.index[0]
        end: Any = ceiling
        if end is None and resident is not None and not resident.empty:
            end = resident.index[-1]
        if start is None or end is None:
            raise ValueError(
                f"no resident frame and no loader for {instrument.symbol!r} "
                f"{kind}@{cadence}: nothing to serve"
            )
        return self._frame_for(instrument, kind, cadence, start, end)

    def seed(
        self, instrument: Any, kind: str, cadence: str, frame: pd.DataFrame
    ) -> None:
        """Pin a frame for a read key so no loader is needed for it.

        A caller that already holds the data (a research run over a frame it
        loaded itself, or a test) pins it here instead of handing this source a
        loader.
        """
        if kind not in self.kinds:
            raise ValueError(f"BacktestDataHandler serves {self.kinds}, got {kind!r}")
        self._frames[self._key(instrument, kind, cadence)] = (
            frame if frame.empty else frame.sort_index()
        )

    # ── resident-frame management ─────────────────────────────────────────
    def _key(self, instrument: Any, kind: str, cadence: str) -> tuple[str, str, str]:
        """The resident-frame key a read names: ``(symbol, kind, cadence)``."""
        return (str(instrument.symbol).upper(), kind, cadence)

    def _frame_for(
        self,
        instrument: Any,
        kind: str,
        cadence: str,
        start,
        end,
    ) -> pd.DataFrame:
        """The resident frame for this read, widened when the window escapes it."""
        key = self._key(instrument, kind, cadence)
        frame = self._frames.get(key)
        if frame is None:
            return self._load(instrument, kind, cadence, start, end)
        if frame.empty:
            frame = self._load(instrument, kind, cadence, start, end)
            return self._frames[key]
        # A read outside the resident span widens it to the union of both — but
        # only when there is a loader to widen from. A seeded source simply has
        # nothing for a window beyond its span, and returns empty.
        if self._loader is None:
            return frame
        start_t, end_t = parse_naive_utc(start, end)
        if start_t < frame.index[0] or end_t > frame.index[-1]:
            lo = min(start_t, frame.index[0])
            hi = max(end_t, frame.index[-1])
            return self._load(instrument, kind, cadence, lo, hi)
        return frame

    def _load(
        self,
        instrument: Any,
        kind: str,
        cadence: str,
        start,
        end,
    ) -> pd.DataFrame:
        """Load ``[start, end]`` through the loader and keep it as the resident frame."""
        if self._loader is None:
            raise ValueError(
                f"no resident frame and no loader for {instrument.symbol!r} "
                f"{kind}@{cadence}: nothing to serve"
            )
        floor, ceiling = self._window if self._window is not None else (None, None)
        lo = (
            max(pd.Timestamp(start), pd.Timestamp(floor))
            if floor is not None
            else start
        )
        hi = (
            min(pd.Timestamp(end), pd.Timestamp(ceiling))
            if ceiling is not None
            else end
        )
        frame = self._loader(instrument, kind, cadence, lo, hi)
        if frame is None:
            frame = pd.DataFrame()
        if not frame.empty:
            frame = frame.sort_index()
        self._frames[self._key(instrument, kind, cadence)] = frame
        return frame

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
        # tz semantics per call).  When the (daily) loaded index is tz-aware we
        # only align the bound for the slice — a transient, not a conversion of
        # the data.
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
