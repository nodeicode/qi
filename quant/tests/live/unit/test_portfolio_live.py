"""Live portfolio wiring + venue account access (spec `portfolio` / `venue`).

Covers:
  - the live execution client streams venue fill events through the same
    Portfolio / Position machinery as backtest (entry opens, close settles);
  - the venue's account access derives a Qi `Portfolio` from real broker
    positions + cash (the broker account is the source of truth; no snapshot
    file is maintained).
"""

from __future__ import annotations

import datetime
import logging
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.portfolio import Portfolio, Side
from quant.venue import AlpacaVenue
from quant.venue.alpaca import (
    AlpacaAccount,
    reconstruct_portfolio_from_account,
)
from quant.venue.live import FillReport, LiveExecutionClient

_logger = logging.getLogger("test_portfolio_live")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_strategy(name: str = "TestStrat_paper") -> MagicMock:
    s = MagicMock()
    s.name = name
    s.env = "paper"
    s.client_name = "paper"
    s.config = type("Cfg", (), {"CAPITAL_PER_TRADE": 0.1})()
    return s


def _make_instrument() -> EquityInstrument:
    return EquityInstrument(symbol="SPY", venue="alpaca")


def _make_client(portfolio: Portfolio | None = None):
    broker = MagicMock()
    broker.submit_order.return_value = MagicMock(id="ord-001")
    strategy = _make_strategy()
    ex = LiveExecutionClient(
        venue=SimpleNamespace(id="alpaca", allows_entry_at=lambda now: True),
        clients={"paper": broker},
        strategies=[strategy],
        portfolio=portfolio,
        logger=_logger,
        # A deterministic full-fill report at the reference price, so the
        # client never needs a real broker order surface in this unit test.
        fill_resolver=lambda order_id, order, client: FillReport(
            order_id, "FILLED", order.quantity, order.quantity, 0.0, 450.0
        ),
    )
    return ex, broker


# ---------------------------------------------------------------------------
# Live execution-client parity wiring
# ---------------------------------------------------------------------------


class TestLiveExecutorParity:
    def test_entry_fill_opens_position(self) -> None:
        pf = Portfolio(starting_equity=10_000.0)
        ex, _ = _make_client(portfolio=pf)
        strategy = _make_strategy()

        order = make_order(_make_instrument(), Side.BUY, 10, strategy=strategy.name)
        fill = ex.submit(order, now=datetime.datetime(2024, 6, 1, 14, 30))

        assert fill is not None
        live_pos = pf.position("alpaca", "SPY")
        assert live_pos is not None
        assert live_pos.signed_qty == 10  # same quantity as the executed order
        assert live_pos.avg_price == pytest.approx(450.0)
        assert live_pos.strategy == "TestStrat_paper"

    def test_exit_fill_closes_through_same_machinery(self) -> None:
        pf = Portfolio(starting_equity=10_000.0)
        ex, _ = _make_client(portfolio=pf)
        strategy = _make_strategy()
        instrument = _make_instrument()

        ex.submit(
            make_order(instrument, Side.BUY, 10, strategy=strategy.name),
            now=datetime.datetime(2024, 6, 1, 14, 30),
        )
        ex.submit(
            make_order(instrument, Side.SELL, 10, strategy=strategy.name),
            now=datetime.datetime(2024, 6, 1, 15, 30),
        )
        assert pf.position("alpaca", "SPY") is None  # closed
        assert len(pf.closed_positions) == 1

    def test_no_portfolio_is_a_noop(self) -> None:
        # Without a portfolio collector, the client still returns the fill;
        # there is simply no account to apply it to.
        ex, _ = _make_client(portfolio=None)
        order = make_order(
            _make_instrument(), Side.BUY, 10, strategy=_make_strategy().name
        )
        fill = ex.submit(order, now=datetime.datetime(2024, 6, 1, 14, 30))
        assert fill is not None


# ---------------------------------------------------------------------------
# Venue account access — the broker account is the source of truth
# ---------------------------------------------------------------------------


def _broker_position(symbol: str, qty: float, avg: float, current: float):
    """A minimal stub of an alpaca position model (the venue is duck-typed)."""
    return SimpleNamespace(
        symbol=symbol,
        qty=qty,
        avg_entry_price=avg,
        current_price=current,
    )


class TestAccountReconstruction:
    def test_derives_open_positions_and_cash_from_broker_state(self) -> None:
        pf = reconstruct_portfolio_from_account(
            [
                _broker_position("SPY", 10, 450.0, 460.0),
                _broker_position("QQQ", -5, 300.0, 310.0),
            ],
            cash=50_000.0,
            venue="alpaca",
        )
        spy = pf.position("alpaca", "SPY")
        qqq = pf.position("alpaca", "QQQ")
        assert spy is not None and spy.signed_qty == 10
        assert qqq is not None and qqq.signed_qty == -5
        assert pf.cash == pytest.approx(50_000.0)
        # current_price rides addon_data so unrealized PnL can be priced later
        assert spy.addon_data["current_price"] == pytest.approx(460.0)

    def test_zero_qty_positions_are_ignored(self) -> None:
        pf = reconstruct_portfolio_from_account(
            [_broker_position("SPY", 0, 450.0, 0.0)], cash=10_000.0
        )
        assert pf.position("alpaca", "SPY") is None


class TestAlpacaVenueAccountAccess:
    def test_reconstruct_portfolio_reads_account(self) -> None:
        account = MagicMock()
        account.read.return_value = (
            [_broker_position("SPY", 10, 100.0, 110.0)],
            5_000.0,
        )
        venue = AlpacaVenue(clients={}, data_source=MagicMock(), account=account)
        pf = venue.reconstruct_portfolio()
        assert pf is not None
        assert pf.position("alpaca", "SPY") is not None
        assert pf.cash == pytest.approx(5_000.0)

    def test_alpaca_account_reads_first_client(self) -> None:
        client = MagicMock()
        client.get_all_positions.return_value = [
            _broker_position("SPY", 10, 100.0, 110.0)
        ]
        account = MagicMock()
        account.cash = "4200.0"
        client.get_account.return_value = account
        acct = AlpacaAccount({"paper": client})
        positions, cash = acct.read()
        assert len(positions) == 1
        assert cash == pytest.approx(4200.0)
