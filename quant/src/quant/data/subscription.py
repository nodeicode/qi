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

# Canonical OPTION_QUOTE snapshot columns — one row per option leg, at a quote
# as-of, with the underlying spot repeated per row as snapshot context. ``asof``
# is naive-UTC; ``expiry`` is the expiry date string (e.g. ``"2026-11-25"``);
# ``option_kind`` is ``"call"`` | ``"put"``; ``bid``/``ask``/``mid`` are the
# two-sided premium ($/share) and ``strike`` the strike price.
OPTION_QUOTE_COLUMNS: tuple[str, ...] = (
    "asof",
    "expiry",
    "strike",
    "option_kind",
    "bid",
    "ask",
    "mid",
    "spot",
)


class Datatype(StrEnum):
    """Typed data kinds the port ships. ``BARS`` is the v1 datatype.

    ``OPTION_QUOTE`` completes the option surface this module already shapes
    (``OPTION_QUOTE_COLUMNS``): a *declared* per-underlying two-sided quote
    feed that the fill-time quote source resolves (see
    ``quant.data.options.OptionQuoteSource``). The engine serves it as a
    best-effort buffer (empty on an unpriced surface) exactly like any other
    subscription datatype.
    """

    BARS = "bars"
    OPTION_QUOTE = "option_quote"


def normalize_bars_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Project *df* onto the canonical bars shape.

    Returns a frame with exactly ``BARS_COLUMNS`` in canonical order, plus
    ``Raw_Close`` when the feed supplied it. Timestamps are left as the handler
    produced them (both roots emit naive-UTC that the engine feeds ``decide``);
    asserting the columns here is what makes the backtest/live shapes agree by
    construction.
    """
    missing = [c for c in BARS_COLUMNS if c not in df.columns]
    if missing:
        raise KeyError(f"bars frame missing canonical columns: {missing}")
    cols = list(BARS_COLUMNS)
    # Carry the unadjusted tradable close through when the feed supplied it, so
    # a price-vs-strike decision (e.g. a proximity manage exit) can compare the
    # actual market price to a raw strike. Live-served prices are raw/unadjusted
    # anyway, so this is live-consistent; adjusted ``Close`` alone would be
    # rescaled for backtest history and mis-scale old dates against raw strikes.
    if "Raw_Close" in df.columns:
        cols = [*cols, "Raw_Close"]
    return df[cols]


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
