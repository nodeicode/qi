"""Venue is the order seam (spec `strategy-authoring` / `execution`).

Verifies the order flow: the author body builds typed ``Order`` objects
through ``instrument.make_order``, the engine submits them to the declared
venue's execution client, and the venue's reported fills feed the Portfolio
the strategy reads. The strategy surface holds only the venue declaration and
typed seams — no broker SDK is reachable. Covers the backtest execution
client's market/limit fill semantics and the no-fill (``None``) paths.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock

import pytest

from quant.core.engine import TradingEngine
from quant.data import Datatype, Subscription
from quant.instruments import EquityInstrument, FutureInstrument
from quant.order import Order, OrderPriceType
from quant.portfolio import Fill, Portfolio, Side
from quant.strategies.base import Strategy
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue import BacktestExecutionClient, BacktestVenue, LiveExecutionClient

_ES = FutureInstrument(symbol="ES", venue="backtest", multiplier=50.0, margin=12_000.0)
_SPY = EquityInstrument(symbol="SPY", venue="backtest")


class OrderStrategy(Strategy):
    """Declares a venue and builds its orders via ``instrument.make_order``."""

    name = "order_strategy"
    venue = "backtest"
    instruments: ClassVar[list] = [_ES]
    subscriptions: ClassVar[list] = [
        Subscription(instrument=_ES, datatype=Datatype.BARS, cadence="1h")
    ]
    config = BaseStrategyConfig(
        PRE_LOAD_DAYS=60,
        INITIAL_CAPITAL=100_000.0,
        MAX_CONCURRENT_POSITIONS=1,
        STOP_LOSS_PERCENT=0.05,
        TAKE_PROFIT_PERCENT=-1.0,
        USE_TRAIL_LOSS=False,
        MAX_HOLDING_MINUTES=60 * 24 * 30,
        MIN_SIGNAL_CONFIDENCE=0.0,
        BASE_SLIPPAGE_FACTOR=0.0,
        instruments=[_ES],
        subscriptions=[
            Subscription(instrument=_ES, datatype=Datatype.BARS, cadence="1h")
        ],
        venue="backtest",
    )

    def decide(self, events, portfolio) -> list:
        # No events/portfolio reading here: the body simply decides to act.
        return [_ES.make_order("BUY", 8, strategy=self.name)]


class _FakeDataHandler:
    """Enough of the data-handler surface for construction (never fetched)."""

    def get_data(self, *args, **kwargs):
        return None


def _engine() -> TradingEngine:
    return TradingEngine(OrderStrategy(), data_handler=_FakeDataHandler())


def _spy_client(submitted: list[Order]):
    """A minimal execution client that captures submitted orders.

    Accepts (and ignores) the shared-loop ``now``/``cadence`` kwargs the engine
    passes through the typed-order seam.
    """
    return type(
        "SpyClient",
        (),
        {"submit": lambda self, order, **kwargs: submitted.append(order) or None},
    )()


# ========================================================================
# Scenario: order built on the instrument and submitted to the venue
# ========================================================================


class TestOrderReachesVenue:
    def test_decide_order_submitted_to_venue_execution_client(self) -> None:
        strategy = OrderStrategy()
        decisions = strategy.decide([], Portfolio(starting_equity=100_000.0))
        assert len(decisions) == 1
        order = decisions[0]
        assert isinstance(order, Order)
        assert order.instrument is _ES
        assert order.side is Side.BUY
        assert order.quantity == 8
        assert order.venue == "backtest"

        submitted: list[Order] = []
        venue = BacktestVenue(execution_client=_spy_client(submitted))
        engine = _engine()

        engine.submit_decisions(venue, decisions)

        assert len(submitted) == 1
        assert submitted[0].side is Side.BUY
        assert submitted[0].quantity == 8
        assert submitted[0].instrument is _ES
        assert submitted[0].strategy == "order_strategy"

    def test_engine_reports_one_fill_per_order(self) -> None:
        strategy = OrderStrategy()
        submissions: list[Order] = []

        class _Client:
            def submit(self, order, **kwargs):
                submissions.append(order)
                return None  # a rejected order still consumes the submit slot

        fills = _engine().submit_decisions(
            BacktestVenue(execution_client=_Client()), strategy.decide([], None)
        )
        assert len(fills) == 1 and fills[0] is None


# ========================================================================
# Scenario: fill reporting feeds the portfolio
# ========================================================================


class TestFillFeedsPortfolio:
    def test_venue_fill_grows_portfolio_exposure(self) -> None:
        pf = Portfolio(starting_equity=100_000.0)
        client = BacktestExecutionClient(
            price_source=lambda _order: 4_500.0, portfolio=pf
        )
        venue = BacktestVenue(execution_client=client)
        order = _ES.make_order("BUY", 8, strategy="order_strategy")

        fills = _engine().submit_decisions(venue, [order])
        assert len(fills) == 1 and fills[0] is not None

        pos = pf.position("backtest", "ES")
        assert pos is not None
        assert pos.qty == 8  # filled quantity updates the schema
        assert pos.direction == 1  # long
        assert pos.avg_price == pytest.approx(4_500.0)
        assert pf.cash == pytest.approx(100_000.0 - 8 * 4_500.0)

    def test_sell_fill_opens_short_side(self) -> None:
        pf = Portfolio(starting_equity=100_000.0)
        client = BacktestExecutionClient(
            price_source=lambda _order: 100.0, portfolio=pf
        )
        order = _SPY.make_order("SELL", 10, strategy="order_strategy")

        _engine().submit_decisions(BacktestVenue(execution_client=client), [order])
        pos = pf.position("backtest", "SPY")
        assert pos is not None and pos.direction == -1 and pos.qty == 10


# ========================================================================
# Scenario: no broker client in the strategy
# ========================================================================


def test_strategy_surface_has_no_broker_client() -> None:
    strategy = OrderStrategy()
    # The strategy declaration surface is venue id + typed seams + config; it
    # never holds a broker object (no client/broker/executor attributes).
    assert strategy.venue == "backtest"
    assert not hasattr(strategy, "client")
    assert not hasattr(strategy, "broker")
    assert not hasattr(strategy, "execution_client")
    assert isinstance(strategy.instruments[0], FutureInstrument)


def test_strategy_surface_ships_no_broker_import() -> None:
    # The declarative authoring surface must not reach a broker SDK: a
    # strategy declares a venue id and typed seams, never a client import.
    from pathlib import Path

    from quant.strategies import base

    source = Path(base.__file__).read_text(encoding="utf-8")
    assert "import alpaca" not in source
    assert "TradingClient" not in source
    assert "# layering-ok" not in source  # no sanctioned sideways import either


# ========================================================================
# Backtest execution client fill semantics
# ========================================================================


class TestBacktestExecutionClient:
    def test_market_order_fills_at_price_source(self) -> None:
        client = BacktestExecutionClient(price_source=lambda _order: 4_500.0)
        fill = client.submit(_ES.make_order("BUY", 4, strategy="s"))
        assert fill is not None
        assert fill.price == pytest.approx(4_500.0)
        assert fill.qty == 4
        assert fill.side is Side.BUY
        assert fill.venue == "backtest"
        assert fill.instrument is _ES

    def test_buy_limit_fills_when_market_below_limit(self) -> None:
        client = BacktestExecutionClient(price_source=lambda _order: 4_400.0)
        fill = client.submit(
            _ES.make_order("BUY", 4, price=4_500.0, price_type=OrderPriceType.LIMIT)
        )
        assert fill is not None and fill.price == pytest.approx(4_400.0)

    def test_buy_limit_not_crossed_returns_none(self) -> None:
        client = BacktestExecutionClient(price_source=lambda _order: 4_600.0)
        fill = client.submit(
            _ES.make_order("BUY", 4, price=4_500.0, price_type=OrderPriceType.LIMIT)
        )
        assert fill is None

    def test_sell_limit_not_crossed_returns_none(self) -> None:
        client = BacktestExecutionClient(price_source=lambda _order: 4_400.0)
        fill = client.submit(
            _ES.make_order("SELL", 4, price=4_500.0, price_type=OrderPriceType.LIMIT)
        )
        assert fill is None

    def test_no_price_source_fills_nothing(self) -> None:
        client = BacktestExecutionClient()  # no price source -> no fill
        assert client.submit(_ES.make_order("BUY", 4)) is None

    def test_zero_market_price_fills_nothing(self) -> None:
        client = BacktestExecutionClient(price_source=lambda _order: 0.0)
        assert client.submit(_ES.make_order("BUY", 4)) is None


def test_composite_fill_styles_settle_identically_and_price() -> None:
    # Iron-condor legs reported per-instrument (per-leg style) vs. collapsed to
    # one net-priced synthetic fill (collapse style) must settle to the same
    # aggregate cash and PnL through the unchanged ledger.
    legs = [
        (Side.BUY, "SPY30C", 4.00),
        (Side.SELL, "SPY35C", 2.10),
        (Side.BUY, "SPY25P", 3.50),
        (Side.SELL, "SPY30P", 1.40),
    ]
    per_leg = Portfolio(starting_equity=100_000.0)
    for side, sym, price in legs:
        per_leg.apply_fill(
            Fill(venue="backtest", symbol=sym, side=side, qty=1, price=price)
        )

    collapsed = Portfolio(starting_equity=100_000.0)
    collapsed.apply_fill(
        Fill(
            venue="backtest",
            symbol="CONDOR-1",
            side=Side.BUY,
            qty=1,
            price=4.00,  # net debit = -Σ (side·price) across the legs
            addon_data={"legs": 4},
        )
    )

    # Cash books identically: -Σ side·price == the collapsed net premium.
    assert per_leg.cash == collapsed.cash

    # Marks: the venue prices each real leg, or nets the same leg marks for the
    # synthetic key. Both styles mark to the same value.
    per_leg_marks = {
        ("backtest", "SPY30C"): 3.00,
        ("backtest", "SPY35C"): 2.50,
        ("backtest", "SPY25P"): 3.00,
        ("backtest", "SPY30P"): 0.90,
    }
    net_mark = 3.00 - 2.50 + 3.00 - 0.90  # 2.60
    collapse_marks = {("backtest", "CONDOR-1"): net_mark}
    assert per_leg.equity(per_leg_marks) == collapsed.equity(collapse_marks)

    # The synthetic key is priced through the pricing source, not silently
    # skipped: market value values the position above cash alone.
    assert collapsed.market_value(collapse_marks) == pytest.approx(net_mark)
    assert collapsed.equity(collapse_marks) == pytest.approx(collapsed.cash + net_mark)


# ========================================================================
# Scenario: one order crosses both venue seams identically (P0.2)
# ========================================================================


class TestVenueSeamParity:
    """The qty floor is aligned: both seams accept fractional magnitudes.

    Backtest always simulated 0.5 shares while the live client silently
    skipped ``qty < 1``; the floor is now positive-quantity in both (the
    Order boundary rejects negative / non-finite quantities upstream). The
    live client is driven by an offline broker stub, so no broker SDK is
    touched.
    """

    @staticmethod
    def _live(portfolio: Portfolio) -> tuple[LiveExecutionClient, MagicMock]:
        """A session-open LiveExecutionClient writing fills into *portfolio*."""
        broker = MagicMock()
        broker.submit_order.return_value = MagicMock(id="o1")
        client = LiveExecutionClient(
            venue=SimpleNamespace(
                id="alpaca",
                allows_entry_at=lambda now: True,
                session_for=lambda now: None,
            ),
            clients={"paper": broker},
            strategies=[],
            portfolio=portfolio,
            price_source=lambda _order: 100.0,
        )
        return client, broker

    def test_fractional_qty_fills_identically_in_both_seams(self) -> None:
        order = _SPY.make_order("BUY", 0.5, strategy="seam")

        bt_fill = BacktestExecutionClient(price_source=lambda _order: 100.0).submit(
            order
        )
        live_client, _ = self._live(Portfolio(starting_equity=100_000.0))
        live_fill = live_client.submit(order, now=datetime(2026, 1, 1, 15, 0))

        assert bt_fill is not None and live_fill is not None
        assert bt_fill.side is live_fill.side is Side.BUY
        assert bt_fill.qty == live_fill.qty == 0.5
        assert bt_fill.price == pytest.approx(100.0)
        assert live_fill.price == pytest.approx(100.0)

    def test_non_positive_qty_rejected_identically_in_both_seams(self) -> None:
        """qty 0 (allowed by the Order boundary) is declined by both seams."""
        order = _SPY.make_order("BUY", 0, strategy="seam")

        bt_fill = BacktestExecutionClient(price_source=lambda _order: 100.0).submit(
            order
        )
        live_client, _ = self._live(Portfolio(starting_equity=100_000.0))
        live_fill = live_client.submit(order, now=datetime(2026, 1, 1, 15, 0))

        assert bt_fill is None
        assert live_fill is None

    def test_str_side_reaches_broker_with_correct_direction(self) -> None:
        """A str side coerced at the boundary keeps its direction live.

        Without the coercion the identity mapping (``is Side.SELL``) would
        route a "SELL" string to the BUY broker request.
        """
        from alpaca.trading.requests import OrderSide  # lazy — heavy SDK import

        order = Order(side="SELL", quantity=1, instrument=_SPY, strategy="seam")
        assert order.side is Side.SELL

        live_client, broker = self._live(Portfolio(starting_equity=100_000.0))
        live_client.submit(order, now=datetime(2026, 1, 1, 15, 0))

        req = broker.submit_order.call_args.args[0]
        assert req.side is OrderSide.SELL
