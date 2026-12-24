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
    """Order a bars frame's canonical columns first, keeping any extras.

    A bars frame MUST carry every ``BARS_COLUMNS`` name — a handler that drops
    one is broken and raises — and MAY carry any number of additional columns
    after them. Extras ride along in their own order and are never silently
    dropped: a feed's ``Raw_Close`` (the unadjusted close execution prices in,
    since signals read the adjusted one) and any column a future data surface
    adds both survive without an edit here. Requiring a superset rather than an
    exact match is what keeps this function from being the list of every column
    any handler might emit.

    A frame already in that shape is returned unchanged, so a read on the
    decision hot path is never a copy. Timestamps are left as the handler
    produced them (both roots emit naive-UTC that the engine feeds ``decide``).
    """
    missing = [c for c in BARS_COLUMNS if c not in df.columns]
    if missing:
        raise KeyError(f"bars frame missing canonical columns: {missing}")
    ordered = [*BARS_COLUMNS, *(c for c in df.columns if c not in BARS_COLUMNS)]
    if tuple(df.columns) == tuple(ordered):
        return df
    return df[ordered]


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
