"""Order journey: placement to terminal state, and the wait for a price.

A broker accepts an order before the fill settles, so an immediate read can see
``filled_qty > 0`` with no price. Reading once and raising loses a fill the
account already holds; inventing a price corrupts the ledger. The client records
every transition and polls until the price arrives.
"""

from __future__ import annotations

import datetime

import pytest

from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.portfolio import Portfolio
from quant.venue.live import (
    FillReport,
    LiveExecutionClient,
    OrderJourney,
    OrderState,
)


def _order(qty: float = 1.0):
    return make_order(
        EquityInstrument(symbol="SPY", venue="paper"), "BUY", qty, strategy="s"
    )


class _Client:
    """The broker surface ``_submit_to_broker`` needs, nothing more."""

    def submit_order(self, request):
        return type("R", (), {"id": "ord-1"})()


def test_state_mapping_covers_the_broker_vocabulary() -> None:
    assert OrderState.from_broker("filled") is OrderState.FILLED
    assert OrderState.from_broker("partially_filled") is OrderState.PARTIALLY_FILLED
    assert OrderState.from_broker("rejected") is OrderState.REJECTED
    assert OrderState.from_broker("canceled") is OrderState.CANCELED
    assert OrderState.from_broker("expired") is OrderState.EXPIRED
    assert OrderState.from_broker("accepted") is OrderState.PLACED
    assert OrderState.from_broker(None) is OrderState.PLACED


def test_journey_tracks_the_latest_state_and_open_orders() -> None:
    journey = OrderJourney()
    journey.record("a", OrderState.PLACED)
    journey.record("a", OrderState.PARTIALLY_FILLED, filled_qty=0.5)
    journey.record("b", OrderState.PLACED)
    journey.record("b", OrderState.FILLED, filled_qty=1.0, avg_price=1.2)

    assert journey.state("a") is OrderState.PARTIALLY_FILLED
    assert journey.state("b") is OrderState.FILLED
    assert journey.state("missing") is None
    assert journey.open_orders() == ["a"]
    assert journey.summary() == {OrderState.PARTIALLY_FILLED: 1, OrderState.FILLED: 1}


def _client_with(resolver, *, portfolio=None, timeout=0.5, poll=0.01):
    client = LiveExecutionClient(
        clients={"paper": _Client()},
        portfolio=portfolio,
        fill_resolver=resolver,
        fill_timeout_s=timeout,
        fill_poll_s=poll,
    )
    client._submit_to_broker = lambda order, broker: "ord-1"
    return client


def test_a_fill_that_reports_its_price_later_is_awaited_not_dropped() -> None:
    """The first read has no price; the client waits instead of raising."""
    reports = iter(
        [
            FillReport("ord-1", "FILLED", 1.0, 1.0, 0.0, None),
            FillReport("ord-1", "FILLED", 1.0, 1.0, 0.0, 1.25),
        ]
    )
    portfolio = Portfolio(starting_equity=1_000.0)
    client = _client_with(lambda *a: next(reports), portfolio=portfolio)

    fill = client.submit(_order(), now=datetime.datetime(2026, 12, 30, 15, 0))

    assert fill is not None
    assert fill.price == pytest.approx(1.25)
    assert portfolio.positions[("paper", "SPY")].qty == 1.0
    assert client.order_state("ord-1") is OrderState.FILLED
    # PLACED, then one FILLED per poll that had no price yet, then the priced one.
    journey = client.order_journey("ord-1")
    assert journey[0].state is OrderState.PLACED
    assert journey[-1].state is OrderState.FILLED
    assert journey[-1].avg_price == pytest.approx(1.25)
    assert all(u.state is not OrderState.REJECTED for u in journey)
    assert client.open_orders() == []


def test_an_unpriced_fill_past_the_deadline_still_names_the_order() -> None:
    """If the price never arrives the order is still traceable, and nothing is booked."""
    client = _client_with(
        lambda *a: FillReport("ord-1", "FILLED", 1.0, 1.0, 0.0, None), timeout=0.05
    )

    with pytest.raises(RuntimeError, match="ord-1"):
        client.submit(_order(), now=datetime.datetime(2026, 12, 30, 15, 0))
    assert client.order_state("ord-1") is OrderState.FILLED
    assert client.order_journey("ord-1")[-1].filled_qty == 1.0


def test_a_partial_fill_is_its_own_state() -> None:
    client = _client_with(
        lambda *a: FillReport("ord-1", "partially_filled", 2.0, 0.5, 1.5, 1.1)
    )

    fill = client.submit(_order(2.0), now=datetime.datetime(2026, 12, 30, 15, 0))

    assert fill is not None and fill.qty == 0.5
    assert client.order_state("ord-1") is OrderState.PARTIALLY_FILLED


def test_quantity_decides_the_state_not_the_broker_label() -> None:
    """A broker that says 'accepted' while already filled is still filled.

    ``open_orders`` is the reconciliation set: an order reported as open after it
    filled would be closed twice.
    """
    assert OrderJourney.state_for("accepted", 1.0, 1.0) is OrderState.FILLED
    assert OrderJourney.state_for("new", 0.5, 2.0) is OrderState.PARTIALLY_FILLED
    assert OrderJourney.state_for("accepted", 0.0, 1.0) is OrderState.PLACED
    assert OrderJourney.state_for("rejected", 0.0, 1.0) is OrderState.REJECTED


def test_a_filled_order_past_the_poll_is_not_left_open() -> None:
    client = _client_with(
        lambda *a: FillReport("ord-1", "accepted", 1.0, 1.0, 0.0, 1.5), timeout=0.2
    )

    fill = client.submit(_order(), now=datetime.datetime(2026, 12, 30, 15, 0))

    assert fill is not None
    assert client.order_state("ord-1") is OrderState.FILLED
    assert client.open_orders() == []


def test_an_accepted_order_is_not_a_full_fill() -> None:
    """A broker that omits ``filled_qty`` has filled nothing yet.

    The old default substituted the requested quantity, so an accepted order read
    as completely filled and the client booked a position the broker did not hold.
    """
    from quant.venue.live import broker_fill_resolver

    class _Broker:
        def get_order_by_id(self, order_id):
            return {"status": "accepted", "qty": "1", "filled_avg_price": None}

    report = broker_fill_resolver("ord-1", _order(), _Broker())

    assert report.status.upper() == "ACCEPTED"
    assert report.filled_qty == 0.0


def test_a_reported_zero_fill_stays_zero() -> None:
    from quant.venue.live import broker_fill_resolver

    class _Broker:
        def get_order_by_id(self, order_id):
            return {"status": "new", "qty": "1", "filled_qty": "0"}

    assert broker_fill_resolver("ord-1", _order(), _Broker()).filled_qty == 0.0
