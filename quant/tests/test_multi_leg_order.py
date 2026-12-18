"""Multi-leg (combo) order primitive: one order, N typed legs.

A combo is how a strategy asks a venue to trade a spread as one unit: the legs
carry their own instrument/side/quantity, and the order keeps a well-defined
primary identity so venue routing and the decision transcript still have a single
instrument to name.
"""

from __future__ import annotations

import pytest

from quant.instruments import EquityInstrument, OptionInstrument, OptionKind
from quant.order import OrderLeg, make_combo
from quant.portfolio.base import Side


def _leg(strike: float, kind: OptionKind, side: Side, qty: float = 1.0):
    underlying = EquityInstrument(symbol="TEST", venue="backtest")
    return OrderLeg(
        instrument=OptionInstrument(
            symbol=f"{'C' if kind is OptionKind.CALL else 'P'}{int(strike)}",
            venue="backtest",
            underlying=underlying,
            strike=strike,
            expiration="2026-12-18",
            option_kind=kind,
        ),
        side=side,
        quantity=qty,
    )


def test_combo_preserves_every_leg_and_a_primary_identity() -> None:
    legs = [
        _leg(105.0, OptionKind.CALL, Side.SELL),
        _leg(107.0, OptionKind.CALL, Side.BUY),
        _leg(95.0, OptionKind.PUT, Side.SELL),
        _leg(93.0, OptionKind.PUT, Side.BUY),
    ]
    order = make_combo(legs, strategy="spread", addon_data={"group_tag": "g1"})

    assert len(order.legs) == 4
    # The first leg is the order's primary identity, so routing/transcripts keep
    # naming one instrument even though four trade.
    assert order.instrument == legs[0].instrument
    assert order.side is legs[0].side
    assert order.quantity == legs[0].quantity
    assert order.strategy == "spread"
    assert order.addon_data["group_tag"] == "g1"
    assert [leg.side for leg in order.legs] == [
        Side.SELL,
        Side.BUY,
        Side.SELL,
        Side.BUY,
    ]


def test_combo_requires_at_least_one_leg() -> None:
    with pytest.raises(ValueError):
        make_combo([])


def test_combo_legs_keep_their_own_quantities() -> None:
    order = make_combo(
        [
            _leg(100.0, OptionKind.CALL, Side.SELL, qty=3.0),
            _leg(102.0, OptionKind.CALL, Side.BUY, qty=3.0),
        ]
    )
    assert [leg.quantity for leg in order.legs] == [3.0, 3.0]
