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
    """Shipped datatype names.

    A subscription's datatype is any non-empty string, not a closed enum member:
    a new data kind (quotes, greeks, a custom signal series) needs only a data
    source registered for that key, never a core edit. These members are the
    names this SDK itself ships and documents.
    """

    BARS = "bars"
    #: Consolidated two-sided option quotes: served by the option-quote data
    #: handler from the same on-disk quote history a live venue reads.
    QUOTES = "quotes"


def normalize_bars_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Project *df* onto the canonical bars shape.

    Returns a frame with exactly ``BARS_COLUMNS`` in canonical order, plus
    ``Raw_Close`` when the feed supplied it. Timestamps are left as the handler
    produced them (both roots emit naive-UTC that the engine feeds ``decide``);
    asserting the columns here is what makes the backtest/live shapes agree by
    construction.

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
    cols = list(BARS_COLUMNS)
    # Carry the unadjusted tradable close through when the feed supplied it, so
    # a price-vs-reference decision (comparing the actual market price to a
    # strike or any raw contract level) sees the true tradable price. Live-
    # served prices are raw/unadjusted anyway, so this stays live-consistent;
    # an adjusted ``Close`` alone would be rescaled over backtest history and
    # mis-scale older dates against raw reference levels.
    if "Raw_Close" in df.columns:
        cols = [*cols, "Raw_Close"]
    return df[cols]


@dataclass(frozen=True)
class Subscription:
    """A strategy-declared ``(instrument, datatype, cadence)`` data request.

    ``instrument`` is the typed instrument (symbol + venue); ``datatype`` is the
    data kind string (``Datatype.BARS`` is the shipped one — any non-empty string
    is legal when a data source is registered for it); ``cadence`` is the bar
    interval string (``"1d"`` / ``"1h"`` / ``"15m"`` / ``"1m"``). ``key`` is the
    canonical identity used to key subscription buffers across backtest replay
    and the live stream.
    """

    instrument: Instrument
    datatype: str
    cadence: str

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, Instrument):
            raise ValueError("Subscription requires a typed Instrument")
        datatype = str(self.datatype)
        if not datatype:
            raise ValueError("Subscription requires a non-empty datatype")
        object.__setattr__(self, "datatype", datatype)
        if not isinstance(self.cadence, str) or not self.cadence:
            raise ValueError("Subscription requires a non-empty cadence string")

    def key(self) -> tuple[str, str, str, str]:
        """Canonical subscription identity ``(venue, symbol, datatype, cadence)``."""
        return (
            self.instrument.venue,
            self.instrument.symbol,
            self.datatype,
            self.cadence,
        )
