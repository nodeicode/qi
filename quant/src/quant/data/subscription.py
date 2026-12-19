"""Typed data subscription surface.

The port generalizes from ``get_historical_data(ticker, start, end, interval)``
to a per-``(instrument, datatype, cadence)`` **subscription** that a strategy
declares and the data handler fulfills. ``bars`` is the engine's decision
datatype; ``quotes``, ``spreads``, ``option_chain``, and ``order_book`` are the
research/execution inputs carried by the same typed surface. ``Subscription``
carries the typed ``Instrument`` (not a bare ticker), the datatype, and the
cadence string, with a canonical ``key`` so backtest replay and the live stream
fulfil the *same* buffer. ``BARS_COLUMNS`` and ``normalize_bars_frame`` pin the
canonical OHLCV shape both roots must emit so research-to-live parity holds by
construction; the other datatypes pin their shapes in ``market_data``.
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
    """Typed market-data kinds a subscription can request.

    ``BARS`` is the OHLCV time series the engine consumes directly. The other
    kinds are research/execution inputs: ``QUOTES`` (top of book),
    ``SPREADS`` (a multi-leg spread priced from its legs), ``OPTION_CHAIN`` (a
    contract cross-section), and ``ORDER_BOOK`` (depth rows). Providers declare
    which kinds they publish; requesting an unpublished kind raises a
    capability error rather than returning a mis-shaped frame.
    """

    BARS = "bars"
    QUOTES = "quotes"
    SPREADS = "spreads"
    OPTION_CHAIN = "option_chain"
    ORDER_BOOK = "order_book"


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
    :class:`Datatype`; ``cadence`` is the bar interval string (``"1d"`` /
    ``"1h"`` / ``"15m"`` / ``"1m"``) for time-series kinds, or a descriptive
    cadence such as ``"snapshot"`` for a cross-section. ``key`` is the canonical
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
