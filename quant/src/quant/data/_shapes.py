"""Canonical bars shape + the stable ``feed`` identity for the data port.

``BARS_COLUMNS`` and ``normalize_bars_frame`` pin the canonical OHLCV shape
every bars-returning handler must emit so research-to-live parity holds by
construction. ``Feed`` is the stable data identity the port is re-keyed on: one
``(venue, symbol, datatype, cadence)`` tuple-nameable as a single frozen
object, replacing the deleted ``Subscription`` surface as the key identity
across the in-memory store, the persistent cache, and the registry offers.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

# Canonical bars output shape — every bars feed returns exactly these columns
# (Title-case, matching the live Alpaca shape and the backtest fixtures).
BARS_COLUMNS: tuple[str, ...] = ("Open", "High", "Low", "Close", "Volume")


def normalize_bars_frame(df: pd.DataFrame) -> pd.DataFrame:
    """Project *df* onto the canonical bars shape.

    Returns a frame with exactly ``BARS_COLUMNS`` in canonical order. Timestamps
    are left as the handler produced them (both roots emit naive-UTC that the
    decision path feeds ``decide``); asserting the columns here is what makes
    the backtest/live shapes agree by construction.
    """
    missing = [c for c in BARS_COLUMNS if c not in df.columns]
    if missing:
        raise KeyError(f"bars frame missing canonical columns: {missing}")
    return df[list(BARS_COLUMNS)]


@dataclass(frozen=True)
class Feed:
    """A stable data identity: one instrument's bars at one cadence.

    Replaces the deleted ``(instrument, datatype, cadence)`` subscription as
    the key identity for the data port (``DataSourceProtocol.get_data(feed,
    start, end, ...)``), the bounded per-feed in-memory store, the persistent
    cache, and registry offers. ``datatype`` is ``"bars"`` (the v1 shipped
    kind); ``cadence`` is the bar interval string (``"1d"`` / ``"1h"`` /
    ``"15m"`` / ``"1m"``). The symbol is normalized to upper-case so one
    ticker always resolves to one identity.
    """

    symbol: str
    venue: str = ""
    datatype: str = "bars"
    cadence: str = "1d"

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol:
            raise ValueError("Feed requires a non-empty symbol")
        object.__setattr__(self, "symbol", self.symbol.upper())
        if self.datatype != "bars":
            raise ValueError(
                f"Feed ships bars only, got {self.datatype!r}; declare the "
                "bars datatype explicitly for the shipped kind"
            )
        if not isinstance(self.cadence, str) or not self.cadence:
            raise ValueError("Feed requires a non-empty cadence string")

    def key(self) -> tuple[str, str, str, str]:
        """Canonical identity ``(venue, symbol, datatype, cadence)``.

        The 4-tuple shape is preserved from the deleted subscription key so the
        replay/decision-record bytes do not change as part of the rename; it
        is the stable identity used to key buffers, cache entries, and offers.
        """
        return (self.venue, self.symbol, self.datatype, self.cadence)

    def __str__(self) -> str:
        return f"{self.venue}:{self.symbol}:{self.datatype}:{self.cadence}"
