"""Venue is the order seam (spec `strategy-authoring` / `execution`).

Verifies the order flow: the author body builds typed ``Order`` objects
through ``make_order(instrument, …)``, the strategy-owned run path submits them
to the declared venue's execution client, and the venue's reported fills feed
the Portfolio the strategy reads. The strategy surface holds only the venue
declaration and typed seams — no broker SDK is reachable. Covers the backtest
execution client's market/limit fill semantics and the no-fill (``None``) paths.
"""

from __future__ import annotations

from datetime import datetime
from functools import partial
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock

import pandas as pd
import pytest

from quant.data import Feed
from quant.instruments import EquityInstrument, FutureInstrument
from quant.order import Order, OrderPriceType, make_order
from quant.portfolio import Fill, Portfolio, Side
from quant.strategies.base import Strategy
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue import BacktestExecutionClient, BacktestVenue, LiveExecutionClient

_ES = FutureInstrument(symbol="ES", venue="backtest", multiplier=50.0, margin=12_000.0)
_SPY = EquityInstrument(symbol="SPY", venue="backtest")


class OrderStrategy(Strategy):
    """Declares a venue and builds its orders via ``make_order(instrument, …)``."""

    name = "order_strategy"
    venue = "backtest"
    instruments: ClassVar[list] = [_ES]
    feeds: ClassVar[list] = [Feed(symbol="ES", venue="backtest", cadence="1h")]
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
        feeds=[Feed(symbol="ES", venue="backtest", cadence="1h")],
        venue="backtest",
    )

    def fetch(self, now, venue) -> None:
        # Data entry: publish the just-closed window of each declared feed
        # (bar-aligned via ``next_closed`` + ``advance_closed``) so decisions
        # run on settled bars.
        data_source = getattr(venue, "data_source", None)
        for feed in self.feeds:
            boundary = self.next_closed(feed, now)
            if boundary is None:
                continue
            get_data = getattr(data_source, "get_data", None)
            if get_data is None:
                continue
            start = boundary - pd.Timedelta(days=60)
            window = get_data(feed, start, boundary)
            self.publish(feed, window, now=now)
            self.advance_closed(feed, boundary)

    def decide(self, data, portfolio) -> list:
        # No data/portfolio reading here: the body simply decides to act.
        return [make_order(_ES, "BUY", 8, strategy=self.name)]


def _frame() -> pd.DataFrame:
    """One settled 1h bar the strategy's run dispatches against."""
    return pd.DataFrame(
        {
            "Open": [100.0],
            "High": [101.0],
            "Low": [99.0],
            "Close": [100.5],
            "Volume": [1000],
        },
        index=pd.DatetimeIndex(["2024-01-02 14:00"]),
    )


def _drive(strategy: Strategy, venue, *, now=None) -> None:
    """Drive one dispatched frame through the strategy-owned run path.

    ``StrategyBase.run_tick`` publishes the frame straight into the delivery
    queue and processes it through the venue session gate → decide → venue
    submission — the one pipeline backtest and live share.
    """
    now = now if now is not None else pd.Timestamp("2024-01-02 15:00")
    strategy.run_tick(strategy.feeds[0], _frame(), now=now, venue=venue)


def _spy_client(submitted: list[Order]):
    """A minimal execution client that captures submitted orders.

    Accepts (and ignores) the shared-loop ``now``/``cadence`` kwargs the run
    path passes through the typed-order seam.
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
        decisions = strategy.decide(_frame(), Portfolio(starting_equity=100_000.0))
        assert len(decisions) == 1
        order = decisions[0]
        assert isinstance(order, Order)
        assert order.instrument is _ES
        assert order.side is Side.BUY
        assert order.quantity == 8
        assert order.venue == "backtest"

        submitted: list[Order] = []
        venue = BacktestVenue(execution_client=_spy_client(submitted))
        _drive(strategy, venue)

        assert len(submitted) == 1
        assert submitted[0].side is Side.BUY
        assert submitted[0].quantity == 8
        assert submitted[0].instrument is _ES
        assert submitted[0].strategy == "order_strategy"

    def test_run_reports_one_fill_per_order(self) -> None:
        """A rejected (None) fill still consumes the order's submit slot."""
        strategy = OrderStrategy()
        submissions: list[Order] = []

        class _Client:
            def submit(self, order, *, now=None, cadence=None):
                del now, cadence
                submissions.append(order)
                return None  # a rejected order still consumes the submit slot

        venue = BacktestVenue(execution_client=_Client())
        record = strategy.run_tick(
            strategy.feeds[0],
            _frame(),
            now=pd.Timestamp("2024-01-02 15:00"),
            venue=venue,
        )
        assert record is not None
        assert len(record["fills"]) == 1 and record["fills"][0] is None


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
        order = make_order(_ES, "BUY", 8, strategy="order_strategy")

        fills = venue.execution_client.submit(order)
        assert isinstance(fills, list) is False and fills is not None
        assert fills.qty == 8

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
        order = make_order(_SPY, "SELL", 10, strategy="order_strategy")

        BacktestVenue(execution_client=client).execution_client.submit(order)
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
        # A fill is only produced when a portfolio is attached to apply to
        # (the typed seam routes every submission through ``_apply_fill``).
        client = BacktestExecutionClient(
            price_source=lambda _order: 4_500.0,
            portfolio=Portfolio(starting_equity=100_000.0),
        )
        fill = client.submit(make_order(_ES, "BUY", 4, strategy="s"))
        assert fill is not None
        assert fill.price == pytest.approx(4_500.0)
        assert fill.qty == 4
        assert fill.side is Side.BUY
        assert fill.venue == "backtest"
        assert fill.instrument is _ES

    def test_buy_limit_fills_when_market_below_limit(self) -> None:
        client = BacktestExecutionClient(
            price_source=lambda _order: 4_400.0,
            portfolio=Portfolio(starting_equity=100_000.0),
        )
        fill = client.submit(
            make_order(_ES, "BUY", 4, price=4_500.0, price_type=OrderPriceType.LIMIT)
        )
        assert fill is not None and fill.price == pytest.approx(4_400.0)

    def test_buy_limit_not_crossed_returns_none(self) -> None:
        client = BacktestExecutionClient(price_source=lambda _order: 4_600.0)
        fill = client.submit(
            make_order(_ES, "BUY", 4, price=4_500.0, price_type=OrderPriceType.LIMIT)
        )
        assert fill is None

    def test_sell_limit_not_crossed_returns_none(self) -> None:
        client = BacktestExecutionClient(price_source=lambda _order: 4_400.0)
        fill = client.submit(
            make_order(_ES, "SELL", 4, price=4_500.0, price_type=OrderPriceType.LIMIT)
        )
        assert fill is None

    def test_no_price_source_fills_nothing(self) -> None:
        # No portfolio either: the seam reports None, never a phantom fill.
        client = BacktestExecutionClient()  # no price source -> no fill
        assert client.submit(make_order(_ES, "BUY", 4)) is None

    def test_zero_market_price_fills_nothing(self) -> None:
        client = BacktestExecutionClient(price_source=lambda _order: 0.0)
        assert client.submit(make_order(_ES, "BUY", 4)) is None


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
        order = make_order(_SPY, "BUY", 0.5, strategy="seam")

        bt_fill = BacktestExecutionClient(
            price_source=lambda _order: 100.0,
            portfolio=Portfolio(starting_equity=100_000.0),
        ).submit(order)
        live_client, _ = self._live(Portfolio(starting_equity=100_000.0))
        live_fill = live_client.submit(order, now=datetime(2026, 1, 1, 15, 0))

        assert bt_fill is not None and live_fill is not None
        assert bt_fill.side is live_fill.side is Side.BUY
        assert bt_fill.qty == live_fill.qty == 0.5
        assert bt_fill.price == pytest.approx(100.0)
        assert live_fill.price == pytest.approx(100.0)

    def test_non_positive_qty_rejected_identically_in_both_seams(self) -> None:
        """qty 0 (allowed by the Order boundary) is declined by both seams."""
        order = make_order(_SPY, "BUY", 0, strategy="seam")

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


# ========================================================================
# Scenario: the fill ledger books identically on both submission paths (P0.3)
# ========================================================================


# The trade-log fields that must agree regardless of the pricing path; the
# ExitTime/DurationMinutes fields differ by design (the unclocked direct seam
# produces untimestamped fills, the tick path stamps them at the fill clock).
_ACCOUNTING_FIELDS = (
    "Signal",
    "Direction",
    "EntryPrice",
    "ExitPrice",
    "Contracts",
    "PnL",
    "Reason",
)


class TestFillLedger:
    """Backtest fill-ledger: direct submit == tick submit, partial PnL at apply.

    The typed-order seam has one ledger: both pricing paths route through
    ``_apply_fill``, realized dollar PnL books at apply time (via
    ``Instrument.pnl``, honoring the multiplier), and each realized portion
    (partial reduction or full close) appends its own trade-log entry so the
    trade-log PnL sums match ``running_equity``. A malformed manage frame
    must be skipped, not crash the end-of-run forced-close sweep.
    """

    _MANAGE_IDX = pd.to_datetime(
        [
            "2024-01-02 13:00",
            "2024-01-02 14:00",
            "2024-01-02 15:00",
            "2024-01-02 16:00",
            "2024-01-02 17:00",
        ]
    )
    _MANAGE_CLOSE = (99.0, 100.0, 105.0, 110.0, 111.0)

    @staticmethod
    def _config() -> BaseStrategyConfig:
        """A zero-slippage config so tick fills price at the raw manage close."""
        return BaseStrategyConfig(
            PRE_LOAD_DAYS=5,
            INITIAL_CAPITAL=100_000.0,
            MAX_CONCURRENT_POSITIONS=1,
            STOP_LOSS_PERCENT=0.05,
            TAKE_PROFIT_PERCENT=-1.0,
            USE_TRAIL_LOSS=False,
            MAX_HOLDING_MINUTES=60 * 24 * 30,
            MIN_SIGNAL_CONFIDENCE=0.0,
            BASE_SLIPPAGE_FACTOR=0.0,
        )

    @staticmethod
    def _ledger(prices: list[float], **kwargs) -> BacktestExecutionClient:
        """A backtest client replaying *prices* through its price source."""
        source = iter(prices)
        return BacktestExecutionClient(
            price_source=lambda _order: next(source),
            portfolio=Portfolio(starting_equity=100_000.0),
            **kwargs,
        )

    @staticmethod
    def _accounting(trade: dict) -> dict:
        """The trade-log facts the two pricing paths must agree on."""
        return {k: trade[k] for k in _ACCOUNTING_FIELDS}

    def test_direct_seam_close_matches_tick_path(self) -> None:
        """Direct (``now=None``) and tick submission produce equal ledgers.

        Open 10 @ 100, reduce 4 @ 105 (realized +20), close 6 @ 110 (realized
        +60): both paths must book +80 into ``running_equity`` and log each
        realized portion (4 shares @ +5, then 6 shares @ +10), so the trade-log
        PnL also sums to +80.
        """
        direct = self._ledger([100.0, 105.0, 110.0])
        tick = BacktestExecutionClient(
            config=self._config(),
            portfolio=Portfolio(starting_equity=100_000.0),
            df_manage=pd.DataFrame(
                {"Close": self._MANAGE_CLOSE}, index=self._MANAGE_IDX
            ),
        )
        spy = partial(make_order, _SPY)
        for order in [
            spy("BUY", 10, strategy="ledger"),
            spy("SELL", 4, strategy="ledger"),
            spy("SELL", 6, strategy="ledger"),
        ]:
            assert direct.submit(order) is not None
        for order, now in [
            (spy("BUY", 10, strategy="ledger"), pd.Timestamp("2024-01-02 13:00")),
            (spy("SELL", 4, strategy="ledger"), pd.Timestamp("2024-01-02 14:00")),
            (spy("SELL", 6, strategy="ledger"), pd.Timestamp("2024-01-02 15:00")),
        ]:
            assert tick.submit(order, now=now, cadence="1h") is not None

        assert direct.running_equity == pytest.approx(80.0)
        assert tick.running_equity == pytest.approx(80.0)
        assert len(direct.trade_log) == len(tick.trade_log) == 2
        for d_trade, t_trade in zip(direct.trade_log, tick.trade_log):
            assert self._accounting(d_trade) == self._accounting(t_trade)
        assert round(sum(t["PnL"] for t in direct.trade_log), 9) == pytest.approx(80.0)
        assert round(sum(t["PnL"] for t in tick.trade_log), 9) == pytest.approx(80.0)
        assert [t["Contracts"] for t in direct.trade_log] == [4, 6]
        assert [t["PnL"] for t in direct.trade_log] == pytest.approx([20.0, 60.0])

    def test_partial_reduction_books_realized_pnl_at_apply_time(self) -> None:
        """A partial reduction realizes PnL immediately, before the close."""
        client = self._ledger([100.0, 105.0, 110.0])
        spy = partial(make_order, _SPY)

        assert client.submit(spy("BUY", 10, strategy="ledger")) is not None
        assert client.running_equity == 0.0  # nothing realized on the open
        assert client.submit(spy("SELL", 4, strategy="ledger")) is not None
        # 4 shares x +5.00 realize now — booked into running_equity AND logged.
        assert client.running_equity == pytest.approx(20.0)
        (partial_entry,) = client.trade_log
        assert partial_entry["Contracts"] == 4
        assert partial_entry["PnL"] == pytest.approx(20.0)

        assert client.submit(spy("SELL", 6, strategy="ledger")) is not None
        assert client.running_equity == pytest.approx(80.0)
        assert sum(t["PnL"] for t in client.trade_log) == pytest.approx(80.0)
        close_entry = client.trade_log[-1]
        assert close_entry["Contracts"] == 6
        assert close_entry["PnL"] == pytest.approx(60.0)

    def test_settle_pnl_honors_instrument_multiplier(self) -> None:
        """Realized PnL is multiplier-inclusive (futures: $50/point)."""
        client = self._ledger([5_000.0, 5_050.0])
        es = partial(make_order, _ES)

        assert client.submit(es("BUY", 1, strategy="ledger")) is not None
        assert client.submit(es("SELL", 1, strategy="ledger")) is not None

        # (5_050 - 5_000) x 50 multiplier x 1 contract = $2,500, not $50.
        assert client.running_equity == pytest.approx(2_500.0)
        (trade,) = client.trade_log
        assert trade["PnL"] == pytest.approx(2_500.0)

    def test_pnl_failure_leaves_account_unchanged(self) -> None:
        """A PnL that cannot be computed must not mutate the account.

        A default/reconstructed instrument has no multiplier, so ``Instrument.pnl``
        raises. The realized PnL is computed before the portfolio is mutated, so
        the failing close leaves the position open and running_equity / trade_log
        untouched instead of applying the fill and then aborting mid-bookkeeping.
        """
        bare = FutureInstrument(symbol="ES", venue="backtest")  # multiplier=None
        client = self._ledger([5_000.0, 5_050.0])

        # Open with the complete declared instrument.
        assert client.submit(make_order(_ES, "BUY", 1, strategy="ledger")) is not None
        assert client.running_equity == 0.0

        # A close via a bare instrument (no multiplier) cannot resolve PnL.
        with pytest.raises(ValueError, match="multiplier"):
            client.submit(make_order(bare, "SELL", 1, strategy="ledger"))

        # Nothing was applied: no PnL booked, position still open.
        assert client.running_equity == 0.0
        assert client.trade_log == []
        assert client.portfolio.position("backtest", "ES") is not None

    def test_exit_order_submitted_verbatim(self) -> None:
        """An author-built opposite-side order is submitted unchanged.

        The decision surface is orders only: the engine no longer translates a
        separate exit type, so the author's closing order must reach the venue
        with the exact side/qty/instrument it specifies.
        """
        submissions: list[Order] = []
        venue = BacktestVenue(execution_client=_spy_client(submissions))
        built = make_order(_ES, Side.SELL, 1, strategy="order_strategy", tag="exit")

        venue.execution_client.submit(built)

        assert len(submissions) == 1
        sub = submissions[0]
        assert sub.side is Side.SELL
        assert sub.quantity == 1
        assert sub.instrument is _ES
        assert sub.strategy == "order_strategy"
        assert sub.tag == "exit"

    def test_force_close_skips_malformed_manage_frame(self) -> None:
        """A manage frame without a tradable close must not crash end-of-run.

        The forced-close sweep skips (and logs) positions it cannot price
        instead of letting ``tradable_close_at``'s KeyError abort the run;
        the position stays open so nothing is silently mis-booked.
        """
        client = BacktestExecutionClient(
            config=self._config(),
            price_source=lambda _order: 100.0,
            portfolio=Portfolio(starting_equity=100_000.0),
            df_manage=pd.DataFrame(
                index=pd.to_datetime(["2024-01-02 15:00"])  # index only, no Close
            ),
        )
        assert client.submit(make_order(_SPY, "BUY", 10, strategy="ledger")) is not None

        client.force_close_remaining()  # must not raise

        assert client.trade_log == []
        assert client.portfolio.position("backtest", "SPY") is not None

    def test_tick_fill_skips_malformed_manage_frame(self) -> None:
        """The tick pricing path skips (logs) when the manage frame is malformed."""
        client = BacktestExecutionClient(
            config=self._config(),
            portfolio=Portfolio(starting_equity=100_000.0),
            df_manage=pd.DataFrame(
                index=pd.to_datetime(["2024-01-02 15:00"])  # index only, no Close
            ),
        )
        fill = client.submit(
            make_order(_SPY, "BUY", 10, strategy="ledger"),
            now=pd.Timestamp("2024-01-02 13:30"),
            cadence="1h",
        )
        assert fill is None
        assert client.trade_log == []
