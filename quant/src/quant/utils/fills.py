"""Fill-space helpers shared by the backtest venue's execution client.

Fill prices come from the *tradable* close of closed bars (``Raw_Close``
preferred, matching the unadjusted execution book) while signals run on
adjusted bars, the fill clock is the bar close plus the caller's feed delay,
and slippage is applied per-direction on entry vs exit. These helpers are a
leaf, so the venue (a port, importable by every layer) can price and clock
fills without importing the terminal ``quant.backtest`` package. The knobs
arrive as plain numbers, so nothing here knows what a strategy config is.
"""

from __future__ import annotations

import datetime

import pandas as pd

from quant.utils.time import _INTRADAY_HOUR, _INTRADAY_MINUTE, calculate_entry_time


def calculate_fill_time(
    signal_timestamp,
    interval: str,
    data_delay_min: int = 0,
) -> pd.Timestamp:
    """Live-parity fill clock: bar close + feed delay for intraday bars.

    Used for both entry and exit fills. Example: a manage/signal bar stamped
    ``T`` with interval ``15m`` and a 15-minute feed delay → fill at ``T+30m``
    wall (the bar closes at ``T+15``, then the delay). Entry: ``09:45`` →
    ``10:15`` ET. Exit: the same rule on the bar that triggered the exit.
    """
    entry = calculate_entry_time(signal_timestamp, interval)
    delay = max(0, int(data_delay_min or 0))

    # Engine timestamps are canonical naive-UTC (validated at the handler
    # boundary); this defensive normalization drops any residue timezone so
    # downstream arithmetic and persistence stay in naive-UTC space.
    if entry.tzinfo is not None:
        entry = entry.tz_convert("UTC").tz_localize(None)

    if delay <= 0:
        return entry
    if interval in _INTRADAY_MINUTE or interval in _INTRADAY_HOUR:
        return pd.Timestamp(entry) + datetime.timedelta(minutes=delay)
    return entry


def tradable_close(frame: pd.DataFrame) -> pd.Series:
    """Return the *tradable* close series for a manage/signals frame.

    Priors from attached Raw_Close (unadjusted, matches the Databento CBBO
    book) — the backtest venue prices in tradable space even when indicators
    run on adjusted ``"all"`` bars. Falls back to ``Close`` when Raw_Close
    was never attached (raw-space runs where Close == Raw_Close anyway).
    """
    if "Raw_Close" in frame.columns:
        return frame["Raw_Close"]
    if "Close" in frame.columns:
        return frame["Close"]
    raise KeyError("frame has neither Raw_Close nor Close")


def tradable_close_at(row: pd.Series) -> float:
    """Scalar tradable close for one bar row (Raw_Close preferred over Close)."""
    row_series = row.to_frame().T if isinstance(row, pd.Series) else row
    return float(tradable_close(row_series).iloc[0])


def apply_slippage(
    slippage_factor: float,
    slippage_per_share: float,
    raw_price: float,
    direction: int,
    is_entry: bool,
) -> float:
    """Apply entry or exit slippage to a raw fill price.

    ``slippage_per_share`` (a fixed currency amount per share) wins when it is
    positive; otherwise ``slippage_factor`` (a fraction of the price) applies;
    both zero leaves the price untouched. Slippage always works against the
    trader: an entry pays up and an exit sells down for a long (``direction``
    ``1``), the mirror image for a short.
    """
    sign = direction if is_entry else -direction
    if slippage_per_share > 0:
        return raw_price + slippage_per_share * sign
    if slippage_factor > 0:
        return raw_price * (1.0 + slippage_factor * sign)
    return raw_price
