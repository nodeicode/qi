"""Multi-leg spread quotes, priced from their leg quotes.

A spread is two or more instruments traded as one price: a futures calendar
spread (sell the near contract, buy the deferred), an option vertical, or a
derivative-on-futures combination. Venues that publish native spread
instruments (Databento's ``FUTURE_SPREAD`` / ``OPTION_SPREAD`` classes) and
venues that only publish legs (Alpaca) are both usable through one shape: the
spread's own bid/ask, derived from the best bid/ask of every leg.

The derivation is deliberately explicit about which side of each leg fills:

* selling the spread sells long legs at their bid and buys short legs at
  their ask;
* buying the spread buys long legs at their ask and sells short legs at their
  bid.

Quotes are state changes, so leg frames are aligned on the union of their
timestamps and forward-filled (never backward-filled): the spread value at
time T uses only quotes that had printed by T. This keeps research replay
free of lookahead and matches how a live spread would be priced.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from quant.data.market_data import (
    QUOTE_COLUMNS,
    normalize_quote_frame,
)
from quant.instruments import Instrument

_SIDES = frozenset({"long", "short"})


@dataclass(frozen=True)
class SpreadLeg:
    """One component of a spread, with its size ratio and direction."""

    instrument: Instrument
    ratio: float = 1.0
    side: str = "long"

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, Instrument):
            raise ValueError("SpreadLeg requires a typed Instrument")
        if self.ratio <= 0:
            raise ValueError("SpreadLeg.ratio must be positive")
        side = self.side.lower()
        if side not in _SIDES:
            raise ValueError("SpreadLeg.side must be 'long' or 'short'")
        object.__setattr__(self, "side", side)

    @property
    def sign(self) -> float:
        """+1 for a long leg, -1 for a short leg."""
        return 1.0 if self.side == "long" else -1.0


@dataclass(frozen=True)
class SpreadSpec:
    """A named, provider-independent multi-leg spread.

    ``symbol`` is the synthetic identifier a strategy uses for its own spread
    (it is not sent to a venue). ``venue`` identifies the market the legs
    trade on and is used for provider routing decisions.
    """

    symbol: str
    legs: tuple[SpreadLeg, ...]
    venue: str = "spread"

    def __post_init__(self) -> None:
        if not self.symbol:
            raise ValueError("SpreadSpec requires a non-empty symbol")
        if not self.legs:
            raise ValueError("SpreadSpec requires at least one leg")
        if len(self.legs) == 1:
            # A one-leg "spread" is just the leg; rejecting it prevents a
            # silently mislabelled single-instrument quote.
            raise ValueError("SpreadSpec requires at least two legs")

    def key(self) -> tuple[str, str]:
        """Identity ``(venue, symbol)`` for buffers and logs."""
        return (self.venue, self.symbol)


def _empty_quote_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {column: pd.Series(dtype="float64") for column in QUOTE_COLUMNS},
        index=pd.DatetimeIndex([], tz=None),
    )


def compose_spread_quotes(
    leg_frames: list[tuple[SpreadLeg, pd.DataFrame]],
) -> pd.DataFrame:
    """Price one spread from canonical leg quote frames.

    Each leg frame is indexed by naive-UTC timestamps and carries
    :data:`~quant.data.market_data.QUOTE_COLUMNS`. Alignment forward-fills each
    leg's last quote over the union of leg timestamps; rows where any leg has
    no quote yet are dropped (no fabricated pre-open spread).
    """
    if not leg_frames:
        return _empty_quote_frame()

    union = pd.DatetimeIndex([])
    for _, frame in leg_frames:
        if frame is None or frame.empty:
            return _empty_quote_frame()
        union = union.union(pd.DatetimeIndex(frame.index))
    union = union.sort_values()
    if len(union) == 0:
        return _empty_quote_frame()

    bid = np.zeros(len(union), dtype="float64")
    ask = np.zeros(len(union), dtype="float64")
    bid_size = np.full(len(union), np.inf, dtype="float64")
    ask_size = np.full(len(union), np.inf, dtype="float64")

    for leg, frame in leg_frames:
        aligned = frame.reindex(union).ffill()
        sign = leg.sign
        ratio = float(leg.ratio)
        if sign > 0:
            bid += sign * ratio * aligned["BidPrice"].to_numpy(dtype="float64")
            ask += sign * ratio * aligned["AskPrice"].to_numpy(dtype="float64")
            leg_bid_size = aligned["BidSize"].to_numpy(dtype="float64") / ratio
            leg_ask_size = aligned["AskSize"].to_numpy(dtype="float64") / ratio
        else:
            bid += sign * ratio * aligned["AskPrice"].to_numpy(dtype="float64")
            ask += sign * ratio * aligned["BidPrice"].to_numpy(dtype="float64")
            leg_bid_size = aligned["AskSize"].to_numpy(dtype="float64") / ratio
            leg_ask_size = aligned["BidSize"].to_numpy(dtype="float64") / ratio
        bid_size = np.minimum(bid_size, leg_bid_size)
        ask_size = np.minimum(ask_size, leg_ask_size)

    out = pd.DataFrame(
        {"BidPrice": bid, "AskPrice": ask, "BidSize": bid_size, "AskSize": ask_size},
        index=union,
    )
    # A leg with no quote yet leaves a NaN price/size; those rows are not a
    # tradable spread and are dropped rather than emitted as half-priced.
    out = out.dropna(subset=["BidPrice", "AskPrice", "BidSize", "AskSize"])
    return normalize_quote_frame(out)


__all__ = ["SpreadLeg", "SpreadSpec", "compose_spread_quotes"]
