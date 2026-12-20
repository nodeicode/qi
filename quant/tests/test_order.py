"""Tests for the typed Order primitive (spec `execution` Typed order primitive).

Covers the canonical ``to_schema`` / ``from_schema`` round-trip across sides,
price contexts, timestamps, and embedded instruments — including an option on
a future — so orders cross the backtest/live seam byte-identically.
"""

from __future__ import annotations

from datetime import UTC, datetime, timezone

import pytest

from quant.core.strategy import _order_record
from quant.instruments import (
    EquityInstrument,
    FutureInstrument,
    InstrumentClass,
    OptionInstrument,
    OptionKind,
)
from quant.order import Order, OrderPriceType
from quant.portfolio.base import Side


def _option_on_future() -> OptionInstrument:
    underlying = FutureInstrument(symbol="ES", venue="paper", multiplier=50)
    return OptionInstrument(
        symbol="ES2406C5000",
        venue="paper",
        underlying=underlying,
        strike=5000,
        expiration="2024-06-21",
        option_kind=OptionKind.CALL,
    )


def test_order_round_trips_equity_through_canonical_schema() -> None:
    inst = EquityInstrument(symbol="SPY", venue="alpaca")
    created = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
    order = Order(
        side=Side.BUY,
        quantity=100,
        instrument=inst,
        price_type=OrderPriceType.LIMIT,
        price=410.25,
        tag="ma-cross",
        strategy="example",
        created_at=created,
        submitted_at=created,
        filled_at=created,
    )
    schema = order.to_schema()
    # The schema is a plain JSON-able dict that round-trips through json.
    import json

    reloaded = json.loads(json.dumps(schema))
    assert Order.from_schema(reloaded) == order


def test_order_venue_is_derived_from_instrument() -> None:
    inst = EquityInstrument(symbol="SPY", venue="alpaca")
    order = Order(side=Side.SELL, quantity=25, instrument=inst)
    assert order.venue == "alpaca"
    # venue survives the round-trip only via the embedded instrument.
    assert Order.from_schema(order.to_schema()).venue == "alpaca"


def test_order_round_trips_option_on_future_underlying() -> None:
    inst = _option_on_future()
    order = Order(side=Side.BUY, quantity=2, instrument=inst)
    rounded = Order.from_schema(order.to_schema())

    assert rounded == order
    assert isinstance(rounded.instrument, OptionInstrument)
    assert isinstance(rounded.instrument.underlying, FutureInstrument)
    assert rounded.instrument.underlying.multiplier == 50
    assert rounded.venue == "paper"


def test_market_order_default_price_context() -> None:
    inst = EquityInstrument(symbol="AAPL", venue="paper")
    order = Order(side=Side.BUY, quantity=10, instrument=inst)
    assert order.price_type is OrderPriceType.MARKET
    assert order.price is None
    assert Order.from_schema(order.to_schema()) == order


def test_order_rejects_negative_quantity() -> None:
    inst = EquityInstrument(symbol="SPY", venue="paper")
    with pytest.raises(ValueError):
        Order(side=Side.BUY, quantity=-1, instrument=inst)


def test_future_order_round_trip() -> None:
    inst = FutureInstrument(symbol="ES", venue="paper", multiplier=50, tick_size=0.25)
    order = Order(side=Side.SELL, quantity=1, instrument=inst)
    assert Order.from_schema(order.to_schema()) == order


def test_from_schema_rejects_unknown_instrument_class() -> None:
    inst = EquityInstrument(symbol="SPY", venue="paper")
    schema = Order(side=Side.BUY, quantity=1, instrument=inst).to_schema()
    schema["instrument"]["__cls__"] = "NotARealInstrument"
    with pytest.raises(ValueError, match="Unsupported instrument class"):
        Order.from_schema(schema)


def test_order_addon_data_round_trips_and_defaults_empty() -> None:
    inst = EquityInstrument(symbol="SPY", venue="alpaca")
    payload = {"legs": ["SPY 2024-06-21 400C", "SPY 2024-06-21 410P"], "net": 1.25}
    order = Order(side=Side.BUY, quantity=1, instrument=inst, addon_data=payload)
    rounded = Order.from_schema(order.to_schema())
    assert rounded == order
    assert rounded.addon_data == payload

    # A standard single-instrument order carries an empty add-on channel, and an
    # older schema without the key still parses (from_schema defaults to {}).
    plain = Order(side=Side.BUY, quantity=10, instrument=inst)
    assert plain.addon_data == {}
    assert Order.from_schema(plain.to_schema()) == plain
    legacy = dict(plain.to_schema())
    legacy.pop("addon_data")
    rebuilt = Order.from_schema(legacy)
    assert rebuilt == plain
    assert rebuilt.addon_data == {}


def test_order_with_addon_data_remains_hashable() -> None:
    # ``addon_data`` is excluded from __hash__ (a dict is unhashable) but kept in
    # __eq__, so an order with a payload is still usable as a key / comparable
    # by value through the round-trip. Pinned ``created_at`` keeps the two orders
    # identical on every hashable field other than the payload.
    inst = EquityInstrument(symbol="SPY", venue="paper")
    created = datetime(2024, 1, 2, tzinfo=UTC)
    a = Order(
        side=Side.BUY,
        quantity=1,
        instrument=inst,
        created_at=created,
        addon_data={"k": [1, 2]},
    )
    b = Order(
        side=Side.BUY,
        quantity=1,
        instrument=inst,
        created_at=created,
        addon_data={"other": 1},
    )
    assert hash(a) == hash(b)


def test_addon_data_never_enters_the_decision_transcript() -> None:
    # The decision transcript record is a pure function of the order's decision
    # shape; add-on data must never leak into it (keeps the two-process
    # determinism fingerprint stable regardless of venue-aided payloads).
    inst = EquityInstrument(symbol="SPY", venue="paper")
    created = datetime(2024, 1, 2, tzinfo=UTC)
    with_addon = Order(
        side=Side.BUY,
        quantity=5,
        instrument=inst,
        created_at=created,
        addon_data={"legs": [], "net": 1.25},
    )
    without_addon = Order(
        side=Side.BUY, quantity=5, instrument=inst, created_at=created
    )
    assert _order_record(with_addon) == _order_record(without_addon)


def test_order_rejects_non_instrument() -> None:
    with pytest.raises(ValueError, match="typed Instrument"):
        Order(side=Side.BUY, quantity=1, instrument="SPY")  # type: ignore[arg-type]


# ===========================================================================
# P0.2 — boundary validation (LIMIT price, str side, non-finite qty)
# ===========================================================================


def test_limit_order_requires_price() -> None:
    """A LIMIT order with no limit price is rejected (it used to fill at market)."""
    inst = EquityInstrument(symbol="SPY", venue="paper")
    with pytest.raises(ValueError, match="LIMIT orders require a price"):
        Order(
            side=Side.BUY,
            quantity=1,
            instrument=inst,
            price_type=OrderPriceType.LIMIT,
        )


def test_market_order_price_remains_optional() -> None:
    """Only a LIMIT order enforces a price — MARKET stays price-less."""
    inst = EquityInstrument(symbol="SPY", venue="paper")
    order = Order(side=Side.BUY, quantity=1, instrument=inst)
    assert order.price_type is OrderPriceType.MARKET
    assert order.price is None


@pytest.mark.parametrize("qty", [float("nan"), float("inf"), float("-inf")])
def test_order_rejects_non_finite_quantity(qty: float) -> None:
    """NaN/±inf quantities are rejected (NaN slips past a ``< 0`` comparison)."""
    inst = EquityInstrument(symbol="SPY", venue="paper")
    with pytest.raises(ValueError, match="finite"):
        Order(side=Side.BUY, quantity=qty, instrument=inst)


def test_str_side_alias_is_coerced_to_side_enum() -> None:
    """``side="BUY"/"SELL"`` normalizes to the typed enum at the boundary.

    The live broker mapping and fill-direction math compare by identity
    (``is Side.BUY``); a bare string would fall through to the wrong branch.
    """
    inst = EquityInstrument(symbol="SPY", venue="paper")
    buy = Order(side="BUY", quantity=1, instrument=inst)  # type: ignore[arg-type]
    sell = Order(side="SELL", quantity=1, instrument=inst)  # type: ignore[arg-type]
    assert buy.side is Side.BUY
    assert sell.side is Side.SELL
    assert buy.to_schema()["side"] == "BUY"


@pytest.mark.parametrize("side", ["buy", "HOLD", "", 1, None])
def test_order_rejects_invalid_side(side) -> None:
    """Anything that is neither a Side member nor a BUY/SELL alias is rejected."""
    inst = EquityInstrument(symbol="SPY", venue="paper")
    with pytest.raises(ValueError, match="Side"):
        Order(side=side, quantity=1, instrument=inst)  # type: ignore[arg-type]


def test_instrument_enum_fields_survive_the_schema_round_trip() -> None:
    """Every enum field of a rebuilt instrument is the member, not its string."""
    underlying = EquityInstrument(symbol="SPY", venue="paper")
    leg = OptionInstrument(
        symbol="C500",
        venue="paper",
        underlying=underlying,
        strike=500.0,
        expiration="2026-01-16",
        option_kind=OptionKind.CALL,
        multiplier=100.0,
    )
    order = Order(side=Side.BUY, quantity=1, instrument=leg)
    rebuilt = Order.from_schema(order.to_schema())
    assert rebuilt.instrument == leg
    restored = rebuilt.instrument
    assert isinstance(restored, OptionInstrument)
    assert restored.option_kind is OptionKind.CALL
    assert restored.instrument_class is InstrumentClass.OPTION
    assert restored.underlying == underlying
    assert isinstance(restored.underlying, EquityInstrument)
    assert restored.underlying.instrument_class is InstrumentClass.EQUITY


def test_a_string_enum_field_is_typed_at_construction() -> None:
    """Loose text is normalized on construction, not only on deserialization."""
    leg = OptionInstrument(
        symbol="C500",
        venue="paper",
        underlying=EquityInstrument(symbol="SPY", venue="paper"),
        strike=500.0,
        expiration="2026-01-16",
        option_kind="call",  # type: ignore[arg-type]
    )
    assert leg.option_kind is OptionKind.CALL
