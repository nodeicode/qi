"""Portfolio primitives — the ``Position`` state machine.

Positions are updated only by fills (never by intent or opinion), progressing
explicitly ``opened -> adjusting -> closed`` as executions arrive. Making fills
the sole driver keeps backtest (fill simulation) and live (venue execution)
feeding the identical state machine, so portfolio and position results are
comparable across environments by construction.

A ``Position`` is an explicit state machine keyed per (venue, symbol): it
transitions ``opened -> adjusting -> closed`` as fills arrive, and ONLY
:meth:`Position.apply` may mutate it. ``Fill`` is the canonical event that both
environments produce — backtest (from fill simulation) and live (from venue
execution) — so position and portfolio semantics plus the metric computations
are the *same functions* in research, backtest, and live (parity by
construction). Fills are aggregated into per-(venue, symbol) positions, and positions
snapshot/recover to a stable dictionary representation round-trip.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import Any

import pandas as pd

from quant._types import Side
from quant.instruments.base import Instrument


class PositionState(StrEnum):
    """Lifecycle a position travels through, exclusively fill-driven."""

    OPENED = "opened"
    ADJUSTING = "adjusting"
    CLOSED = "closed"


@dataclass(frozen=True)
class Fill:
    """A single controller-and-venue-executed fill (the only position mutator).

    ``qty`` is a non-negative magnitude; ``side`` gives the direction. ``venue``
    and ``symbol`` key the position; an optional typed :class:`Instrument` keeps
    the (venue, symbol) key source of truth (``ticker`` string sugar preserved).
    """

    venue: str
    symbol: str
    side: Side
    qty: float
    price: float
    strategy: str | None = None
    timestamp: Any = None
    instrument: Instrument | None = None
    order_id: str | None = None
    # Passive venue-defined add-on channel (JSON-serializable), carried verbatim
    # through snapshots and into any Position opened from this fill; never read
    # by ledger math. Excluded from __hash__ (a dict is unhashable).
    addon_data: dict[str, Any] = field(default_factory=dict, hash=False)

    @property
    def delta(self) -> float:
        """Signed quantity: ``+qty`` for BUY, ``-qty`` for SELL."""
        return self.qty if self.side is Side.BUY else -self.qty

    @property
    def key(self) -> tuple[str, str]:
        """Position identity ``(venue, symbol)`` — the portfolio keying unit."""
        if self.instrument is not None:
            return self.instrument.key()
        return (self.venue, self.symbol)

    def _snapshot(self) -> dict[str, Any]:
        return {
            "venue": self.venue,
            "symbol": self.symbol,
            "side": self.side.value,
            "qty": self.qty,
            "price": self.price,
            "strategy": self.strategy,
            "timestamp": None if self.timestamp is None else str(self.timestamp),
            "order_id": self.order_id,
            "addon_data": self.addon_data,
        }


class Position:
    """Explicit per-(venue, symbol) state machine driven only by fills.

    Created from an opening fill in the ``opened`` state. Each subsequent fill
    moves the state via the canonical accounting rules:

    * same-direction fill  -> ``adjusting`` (quantity + weighted average price);
    * opposing fill that reduces without closing -> ``adjusting``
      (average price unchanged, partial realized PnL recorded);
    * opposing fill that brings quantity to zero -> ``closed``;
    * overshooting opposing fill -> ``closed`` on this position, returning the
      residual fill (same side) for the portfolio to open a flipped position.

    `apply` is the only mutator; nothing here is changed by side effects.
    """

    def __init__(
        self,
        opening_fill: Fill,
        *,
        signal: str = "BUY",
        confidence: float = 0.0,
    ) -> None:
        self.key = opening_fill.key
        self.venue, self.symbol = self.key
        self.instrument = opening_fill.instrument
        self.strategy = opening_fill.strategy
        self.signal = signal
        self.confidence = confidence
        self.addon_data = dict(opening_fill.addon_data)
        self.entry_time = opening_fill.timestamp
        self.entry_price = float(opening_fill.price)
        self.order_ids: list[str] = (
            [opening_fill.order_id] if opening_fill.order_id else []
        )

        self.state: PositionState = PositionState.OPENED
        self.signed_qty = opening_fill.delta
        self.avg_price = float(opening_fill.price)
        self.cost_basis = abs(self.signed_qty) * self.avg_price
        self._realized = 0.0
        # Extras preserved verbatim across a snapshot round-trip.
        self._extras: dict[str, Any] = {}

    # ── Read-only views ───────────────────────────────────────────────────
    @property
    def qty(self) -> float:
        """Magnitude of the position."""
        return abs(self.signed_qty)

    @property
    def direction(self) -> int:
        """``1`` long, ``-1`` short."""
        return 1 if self.signed_qty >= 0 else -1

    @property
    def realized_pnl(self) -> float:
        """Realized PnL across every closed portion of this position."""
        return self._realized

    # ── Mark-to-market ────────────────────────────────────────────────────
    def market_value(self, price: float) -> float:
        """Value of the open position at current *price* (signed)."""
        return self.signed_qty * float(price)

    def unrealized_pnl(self, price: float) -> float:
        """Unrealized PnL of the open quantity at current *price*."""
        return self.signed_qty * (float(price) - self.avg_price)

    # ── The only mutator ──────────────────────────────────────────────────
    def apply(self, fill: Fill) -> Fill | None:
        """Apply *fill*, transitioning state; return a residual (flip) fill.

        Raises if the position is already closed (the portfolio must create a
        fresh position for a new opening fill).
        """
        if self.state is PositionState.CLOSED or self.signed_qty == 0:
            raise ValueError(
                f"position {self.key} is closed; open a new Position from the fill"
            )
        if fill.order_id:
            self.order_ids.append(fill.order_id)

        delta = fill.delta
        if delta == 0:
            return None

        if (delta > 0 and self.signed_qty > 0) or (delta < 0 and self.signed_qty < 0):
            # Same-direction fill -> adjusting with a weighted average price.
            total = self.signed_qty + delta
            self.avg_price = (
                self.avg_price * abs(self.signed_qty) + fill.price * abs(delta)
            ) / abs(total)
            self.signed_qty = total
            self.cost_basis = abs(total) * self.avg_price
            self.state = PositionState.ADJUSTING
            return None

        # Opposing fill: reduce (or fully close) the open quantity.
        close_qty = min(abs(delta), abs(self.signed_qty))
        direction_sign = 1 if self.signed_qty > 0 else -1
        self._realized += close_qty * direction_sign * (fill.price - self.avg_price)

        if abs(delta) > close_qty:
            # Overshoot: this position closes fully; the residual reopens
            # flipped. Enforce the CLOSED invariant: zero quantity, zero cost
            # basis, and a reset average price (no open-accounting residue).
            remnant = abs(delta) - close_qty
            self.signed_qty = 0
            self.avg_price = 0.0
            self.cost_basis = 0.0
            self.state = PositionState.CLOSED
            return replace(fill, qty=remnant)

        self.signed_qty += delta
        if self.signed_qty == 0:
            # Full close: shed the open-accounting fields (cost basis and
            # average price) so a closed position reads a clean zero state.
            self.avg_price = 0.0
            self.cost_basis = 0.0
            self.state = PositionState.CLOSED
        else:
            self.cost_basis = abs(self.signed_qty) * self.avg_price
            self.state = PositionState.ADJUSTING
        return None

    # ── Snapshot (live persistence / recovery) ───────────────────────────
    def _snapshot(self) -> dict[str, Any]:
        """Persistence view of one position (open or settled).

        ``entry_time`` is carried verbatim (the original timestamp object, not
        a string) and ``extras`` carries the canonical-schema extras payload,
        so recovery rebuilds an equal position; the trader's JSON layer
        stringifies timestamps on write and ``_from_snapshot`` parses them back.
        """
        return {
            "venue": self.venue,
            "symbol": self.symbol,
            "strategy": self.strategy,
            "signal": self.signal,
            "confidence": self.confidence,
            "entry_time": self.entry_time,
            "entry_price": self.entry_price,
            "state": self.state.value,
            "signed_qty": self.signed_qty,
            "avg_price": self.avg_price,
            "cost_basis": self.cost_basis,
            "realized": self._realized,
            "order_ids": list(self.order_ids),
            "addon_data": self.addon_data,
            "extras": dict(self._extras),
        }

    @staticmethod
    def _from_snapshot(snap: dict[str, Any]) -> Position:
        raw_entry = snap.get("entry_time")
        entry_time = pd.Timestamp(raw_entry) if raw_entry is not None else None
        pos = Position(
            Fill(
                venue=str(snap["venue"]),
                symbol=str(snap["symbol"]),
                side=Side.BUY if float(snap["signed_qty"]) >= 0 else Side.SELL,
                qty=abs(float(snap["signed_qty"])),
                price=float(snap["avg_price"]),
                strategy=snap.get("strategy"),
                timestamp=entry_time,
            ),
            signal=str(snap.get("signal", "BUY")),
            confidence=float(snap.get("confidence", 0.0)),
        )
        pos.signed_qty = float(snap["signed_qty"])
        pos.avg_price = float(snap["avg_price"])
        pos.cost_basis = float(snap["cost_basis"])
        pos._realized = float(snap["realized"])
        pos.state = PositionState(str(snap["state"]))
        pos.entry_time = entry_time  # parsed back from the persisted value
        pos.entry_price = float(snap["entry_price"])
        pos.order_ids = list(snap.get("order_ids") or [])
        pos.addon_data = dict(snap.get("addon_data") or {})
        pos._extras = dict(snap.get("extras") or {})
        return pos

    def __eq__(self, other: object) -> bool:
        """Value equality across the full recoverable state.

        Two positions are equal when every persisted field matches: identity
        key, entry facts, live accounting, realized PnL, the full fill-order
        history, the add-on channel, and the extras payload — so a snapshot
        recovery that round-trips verbatim compares equal to the original.
        """
        if not isinstance(other, Position):
            return NotImplemented
        return (
            (self.venue, self.symbol) == (other.venue, other.symbol)
            and self.strategy == other.strategy
            and self.signal == other.signal
            and self.confidence == other.confidence
            and self.entry_time == other.entry_time
            and self.entry_price == other.entry_price
            and self.state == other.state
            and self.signed_qty == other.signed_qty
            and self.avg_price == other.avg_price
            and self.cost_basis == other.cost_basis
            and self._realized == other._realized
            and self.order_ids == other.order_ids
            and self.addon_data == other.addon_data
            and self._extras == other._extras
        )

    __hash__ = None  # mutable, fill-driven state machine: value-equal, unhashable

    def __repr__(self) -> str:  # pragma: no cover - debug aid
        return (
            f"Position({self.venue}:{self.symbol} qty={self.signed_qty:g} "
            f"avg={self.avg_price:g} state={self.state.value})"
        )
