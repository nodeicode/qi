"""Typed order primitive (strategy-dataflow).

The single shaped object a strategy hands to a venue's execution client: a
side, a non-negative quantity, the typed instrument, the price context, and
relevant timestamps. It exposes a canonical ``to_schema`` / ``from_schema``
pair so an ``Order`` crosses the backtest/live seam (and any network boundary)
byte-identically — serialization into a plain JSON-able dictionary and back
reconstructs an equal order, with the typed ``Instrument`` embedded verbatim
so the venue/portfolio seam never needs a separate lookup.

``venue`` is *derived* from the embedded instrument (an instrument always
carries its venue), so the two can never diverge and there is a single source
of truth for where an order executes.
"""

from __future__ import annotations

import dataclasses
import enum
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from quant._types import OrderPriceType, Side
from quant.instruments.base import Instrument
from quant.instruments.equity import EquityInstrument
from quant.instruments.future import FutureInstrument
from quant.instruments.option import OptionInstrument

# name -> dataclass constructor, used to rebuild an embedded instrument from
# its canonical schema. Only the shipped concrete types are considered.
_INSTRUMENT_CLASSES: dict[str, type[Instrument]] = {
    EquityInstrument.__name__: EquityInstrument,
    FutureInstrument.__name__: FutureInstrument,
    OptionInstrument.__name__: OptionInstrument,
}


def _inst_to_schema(inst: Instrument) -> dict:
    """Canonical instrument serialization used inside the order schema.

    ``__cls__`` names the concrete constructor and ``fields`` carries every
    dataclass field; nested instruments (an option's ``underlying``) and enums
    are serialized recursively / to their ``.value`` so the plain dictionary
    round-trips back into an equal frozen instrument.
    """
    fields: dict[str, Any] = {}
    for f in dataclasses.fields(inst):
        value = getattr(inst, f.name)
        if isinstance(value, Instrument):
            fields[f.name] = _inst_to_schema(value)
        elif isinstance(value, enum.Enum):
            fields[f.name] = value.value
        else:
            fields[f.name] = value
    return {"__cls__": type(inst).__name__, "fields": fields}


def _inst_from_schema(schema: dict) -> Instrument:
    """Rebuild a typed instrument from ``_inst_to_schema``'s canonical dict."""
    cls_name = schema["__cls__"]
    try:
        cls = _INSTRUMENT_CLASSES[cls_name]
    except KeyError:
        raise ValueError(
            f"Unsupported instrument class in order schema: {cls_name!r}"
        ) from None
    fields: dict[str, Any] = {}
    for key, value in schema["fields"].items():
        if isinstance(value, dict) and "__cls__" in value:
            fields[key] = _inst_from_schema(value)
        else:
            fields[key] = value
    # The field values are heterogeneous; strings stand in for StrEnum members
    # (archived via ``.value``) that the concrete dataclass constructor restores.
    return cls(**fields)


def _ts_to_str(ts: datetime | None) -> str | None:
    """Serialize a timestamp to an ISO string (or None) for the schema."""
    return None if ts is None else ts.isoformat()


def _coerce_side(side: Side | str) -> Side:
    """Normalize a ``Side`` or its ``"BUY"``/``"SELL"`` alias to the typed enum.

    The broker mapping and fill-direction math compare by identity
    (``is Side.BUY``), so a bare string that reached the dataclass would
    silently flip both directions to SELL; anything that is neither a member nor
    one of the two aliases is rejected here.
    """
    try:
        return Side(side)
    except ValueError as exc:
        raise ValueError(
            f"side must be a Side member or 'BUY'/'SELL', got {side!r}"
        ) from exc


def _ts_from_str(ts: str | None) -> datetime | None:
    """Deserialize an ISO string (or None) back into a timestamp."""
    return None if ts is None else datetime.fromisoformat(ts)


@dataclass(frozen=True)
class OrderLeg:
    """One leg of a multi-leg (combo) order.

    Carries exactly what an execution surface needs to fill a single leg in
    isolation: the typed ``instrument``, the ``side`` (from the instrument's
    frame), and a non-negative ``quantity`` magnitude. ``venue`` is always the
    leg instrument's venue — a combo order's legs all share one venue by
    construction. An ``OrderLeg`` is the composable building block of a combo
    ``Order``; a single-leg order is the degenerate one-leg case expressed on
    the ``Order`` itself (its ``instrument``/``side``/``quantity`` fields).
    """

    instrument: Instrument
    side: Side
    quantity: float

    def __post_init__(self) -> None:
        object.__setattr__(self, "side", _coerce_side(self.side))
        if (
            self.quantity is None
            or not math.isfinite(self.quantity)
            or self.quantity < 0
        ):
            raise ValueError("OrderLeg requires a finite, non-negative quantity")
        if not isinstance(self.instrument, Instrument):
            raise ValueError("OrderLeg requires a typed Instrument")


@dataclass(frozen=True)
class Order:
    """A strategy's intent, expressed for a venue's execution client.

    ``quantity`` is a non-negative magnitude; ``side`` gives the direction from
    the instrument's frame (BUY adds to the long side). ``venue`` is always the
    embedded instrument's venue — there is no separate venue field.
    ``price_type`` distinguishes a MARKET from a LIMIT order; ``price`` is the
    limit price for a LIMIT order and is left None for MARKET. ``tag`` carries
    free-form attribution. The timestamps track the order's journey through the
    seam: ``created_at`` (set at construction), then optional ``submitted_at``
    and ``filled_at`` recorded by the venue.

    A combo (multi-leg) order additionally carries a non-empty ``legs`` tuple;
    the ``instrument``/``side``/``quantity`` fields then name the primary leg
    (the first in ``legs``) so the single-order contract with the execution
    surface (venue derivation, transcript record) still holds. A single-leg
    order leaves ``legs`` empty and fills from its own ``instrument`` — fully
    backward compatible with the pre-combo order shape.
    """

    side: Side
    quantity: float
    instrument: Instrument
    price_type: OrderPriceType = OrderPriceType.MARKET
    price: float | None = None
    tag: str | None = None
    strategy: str | None = None
    created_at: datetime | None = dataclasses.field(
        default_factory=lambda: datetime.now(UTC)
    )
    submitted_at: datetime | None = None
    filled_at: datetime | None = None
    # Multi-leg combo: empty for a standard single-instrument order; non-empty
    # for a combo whose legs are each filled and aggregated into per-instrument
    # positions (see :func:`make_combo`). Included in ``to_schema``/``from_schema``
    # so a combo crosses the seam byte-identically.
    legs: tuple[OrderLeg, ...] = dataclasses.field(default_factory=tuple)
    # Passive venue-defined add-on channel (JSON-serializable): carried verbatim
    # through ``to_schema``/``from_schema`` and never read by the decision path.
    # Empty for standard single-instrument orders. Excluded from ``__hash__``
    # (the dict is unhashable) but kept in ``__eq__`` so a round-trip compares it.
    addon_data: dict[str, Any] = dataclasses.field(default_factory=dict, hash=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "side", _coerce_side(self.side))
        if (
            self.quantity is None
            or not math.isfinite(self.quantity)
            or self.quantity < 0
        ):
            raise ValueError("Order requires a finite, non-negative quantity")
        if not isinstance(self.instrument, Instrument):
            raise ValueError("Order requires a typed Instrument")
        if self.price_type is OrderPriceType.LIMIT and self.price is None:
            raise ValueError("LIMIT orders require a price")
        for leg in self.legs:
            if not isinstance(leg, OrderLeg):
                raise ValueError("Order.legs must contain only OrderLeg")
        # For a combo, the order's primary ``instrument`` must name the first
        # leg so venue derivation (``Order.venue``) follows the single source
        # of truth consistently. Legs beyond the first may legitimately have
        # their own instruments (multi-leg spreads hold distinct strikes/kinds).
        if self.legs and self.instrument != self.legs[0].instrument:
            raise ValueError("Order.legs[0] must be the order's primary instrument")

    @property
    def venue(self) -> str:
        """Execution venue — always the embedded instrument's venue (single source)."""
        return self.instrument.venue

    def _leg_to_schema(self, leg: OrderLeg) -> dict:
        """Canonical serialization of one combo leg (instrument + side + qty)."""
        return {
            "instrument": _inst_to_schema(leg.instrument),
            "side": leg.side.value,
            "quantity": leg.quantity,
        }

    # ── canonical schema round-trip ────────────────────────────────────────
    def to_schema(self) -> dict:
        """Serialize to a plain JSON-able dictionary (byte-identical across seams)."""
        return {
            "side": self.side.value,
            "quantity": self.quantity,
            "instrument": _inst_to_schema(self.instrument),
            "price_type": self.price_type.value,
            "price": self.price,
            "tag": self.tag,
            "strategy": self.strategy,
            "created_at": _ts_to_str(self.created_at),
            "submitted_at": _ts_to_str(self.submitted_at),
            "filled_at": _ts_to_str(self.filled_at),
            "addon_data": self.addon_data,
            "legs": [self._leg_to_schema(leg) for leg in self.legs],
        }

    @classmethod
    def from_schema(cls, schema: dict) -> Order:
        """Rebuild an equal ``Order`` from :meth:`to_schema`'s canonical dict."""
        legs = tuple(
            OrderLeg(
                instrument=_inst_from_schema(leg["instrument"]),
                side=Side(leg["side"]),
                quantity=leg["quantity"],
            )
            for leg in schema.get("legs") or []
        )
        return cls(
            side=Side(schema["side"]),
            quantity=schema["quantity"],
            instrument=_inst_from_schema(schema["instrument"]),
            price_type=OrderPriceType(schema["price_type"]),
            price=schema.get("price"),
            tag=schema.get("tag"),
            strategy=schema.get("strategy"),
            created_at=_ts_from_str(schema.get("created_at")),
            submitted_at=_ts_from_str(schema.get("submitted_at")),
            filled_at=_ts_from_str(schema.get("filled_at")),
            addon_data=schema.get("addon_data", {}),
            legs=tuple(legs),
        )


def make_combo(
    legs: list[OrderLeg],
    *,
    price_type: OrderPriceType | None = None,
    tag: str | None = None,
    strategy: str | None = None,
    addon_data: dict | None = None,
) -> Order:
    """Build a multi-leg (combo) ``Order`` from an ordered ``legs`` list.

    The first leg becomes the order's primary ``instrument``/``side``/``quantity``
    (so ``Order.venue`` and the decision transcript stay well-defined); all legs
    are preserved in ``Order.legs`` for a venue to fill each independently and
    aggregate into per-instrument positions. ``addon_data`` may carry the
    venue-facing composite identity (group tag, leg-set, fill directives)
    verbatim. A combo order is MARKET by default unless ``price_type`` is given.
    """
    if not legs:
        raise ValueError("make_combo requires at least one leg")
    primary = legs[0]
    return Order(
        side=primary.side,
        quantity=primary.quantity,
        instrument=primary.instrument,
        price_type=price_type or OrderPriceType.MARKET,
        tag=tag,
        strategy=strategy,
        addon_data=dict(addon_data or {}),
        legs=tuple(legs),
    )


def make_order(
    instrument: Instrument,
    side: Side | str,
    qty: float,
    *,
    price: float | None = None,
    price_type: OrderPriceType | None = None,
    tag: str | None = None,
    strategy: str | None = None,
) -> Order:
    """Build a typed ``Order`` bound to *instrument*.

    ``side`` accepts a ``Side`` member or the string alias (``"BUY"`` /
    ``"SELL"``); ``qty`` is a non-negative magnitude. A ``price`` without an
    explicit ``price_type`` produces a LIMIT order; otherwise the order is
    MARKET. ``venue`` is derived from the instrument, so the order can never
    point at a different venue than its instrument. Order construction is an
    order-layer concern (not an instrument method), so the instrument package
    never has to import the order primitive — keeping the module graph acyclic.
    """
    side_member = Side(side.upper()) if isinstance(side, str) else side
    if price_type is None:
        price_type = (
            OrderPriceType.LIMIT if price is not None else OrderPriceType.MARKET
        )
    return Order(
        side=side_member,
        quantity=qty,
        instrument=instrument,
        price_type=price_type,
        price=price,
        tag=tag,
        strategy=strategy,
    )
