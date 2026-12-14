"""Typed data subscription surface.

The port generalizes from ``get_historical_data(ticker, start, end, interval)``
to a per-``(instrument, datatype, cadence)`` **subscription** that a strategy
declares and the data handler fulfills. ``bars`` is the shipped datatype.
``Subscription`` carries the typed ``Instrument`` (not a bare ticker), the
datatype, and the cadence string, with a canonical ``key`` so backtest replay
and the live stream fulfil the *same* buffer. ``BARS_COLUMNS`` and
``normalize_bars_frame`` pin the canonical OHLCV shape both roots must emit so
research-to-live parity holds by construction.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

import pandas as pd

from quant.instruments import Instrument

# Canonical bars output shape — every bars subscription returns exactly these
# columns (Title-case, matching the live Alpaca shape and the backtest fixtures).
BARS_COLUMNS: tuple[str, ...] = ("Open", "High", "Low", "Close", "Volume")


class Datatype(StrEnum):
    """Typed data kinds the port ships. ``BARS`` is the v1 datatype."""

    BARS = "bars"


def normalize_bars_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Project *df* onto the canonical bars shape.

    Returns a frame with exactly ``BARS_COLUMNS`` in canonical order. Timestamps
    are left as the handler produced them (both roots emit naive-UTC that the
    engine feeds ``decide``); asserting the columns here is what makes the
    backtest/live shapes agree by construction.

    A frame already carrying ``BARS_COLUMNS`` in canonical order is returned
    unchanged: both shipped handlers serve exactly this shape, so projecting
    would allocate a redundant per-read copy on the decision path. Non-canonical
    frames (legacy shapes, reordering, missing columns) still normalize or
    raise.
    """
    if tuple(df.columns) == BARS_COLUMNS:
        return df
    missing = [c for c in BARS_COLUMNS if c not in df.columns]
    if missing:
        raise KeyError(f"bars frame missing canonical columns: {missing}")
    return df[list(BARS_COLUMNS)]


@dataclass(frozen=True)
class Subscription:
    """A strategy-declared ``(instrument, datatype, cadence)`` data request.

    ``instrument`` is the typed instrument (symbol + venue); ``datatype`` is a
    :class:`Datatype` (``bars`` today); ``cadence`` is the bar interval string
    (``"1d"`` / ``"1h"`` / ``"15m"`` / ``"1m"``). ``key`` is the canonical
    identity used to key subscription buffers across backtest replay and the
    live stream.
    """

    instrument: Instrument
    datatype: Datatype
    cadence: str

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, Instrument):
            raise ValueError("Subscription requires a typed Instrument")
        datatype = (
            Datatype(self.datatype)
            if not isinstance(self.datatype, Datatype)
            else self.datatype
        )
        object.__setattr__(self, "datatype", datatype)
        if not isinstance(self.cadence, str) or not self.cadence:
            raise ValueError("Subscription requires a non-empty cadence string")

    def key(self) -> tuple[str, str, Datatype, str]:
        """Canonical subscription identity ``(venue, symbol, datatype, cadence)``."""
        return (
            self.instrument.venue,
            self.instrument.symbol,
            self.datatype,
            self.cadence,
        )


@dataclass(frozen=True)
class SettledBar:
    """One settled bars row emitted by a data stream / replay.

    ``timestamp`` is the bar OPEN stamp (naive-UTC); ``time_closed`` is the
    instant the bar closes (``timestamp + cadence`` intraday, session close
    for daily-or-longer). A ``StrategyBase.fetch`` reads its window via the
    venue's ``get_data`` for each settled bar it acts on.
    """

    symbol: str
    cadence: str
    timestamp: pd.Timestamp
    open: float
    high: float
    low: float
    close: float
    volume: float

    @property
    def time_closed(self) -> pd.Timestamp:
        from quant.utils.time import (  # noqa: PLC0415  # leaf stays import-light
            bar_close_utc,
        )

        return bar_close_utc(self.timestamp, self.cadence)


@dataclass(frozen=True)
class SettledQuote:
    """One settled consolidated quote row (underlying spot or a leg)."""

    symbol: str
    asof: pd.Timestamp
    bid: float
    ask: float

    @property
    def mid(self) -> float:
        return (self.bid + self.ask) / 2.0


@dataclass(frozen=True)
class SettledSeriesPoint:
    """One settled non-bar series point (e.g. a FRED print) emitted by a
    scheduled/series channel."""

    series: str
    timestamp: pd.Timestamp
    value: float
