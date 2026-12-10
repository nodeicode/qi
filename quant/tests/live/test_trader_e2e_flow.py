import datetime
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

from quant.data import Datatype, Subscription
from quant.instruments import EquityInstrument
from quant.live.protocols import LiveStrategyProtocol
from quant.live.trader import UnifiedTrader
from quant.order import make_order
from quant.portfolio import Fill, Side
from quant.strategies.base import Strategy
from quant.strategies.sizing import size_equity_lot
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue import AlpacaVenue
from quant.venue.alpaca import AlpacaAccount

# Alpaca is stubbed per-test by the autouse fixture in tests/live/conftest.py.

_SPY = EquityInstrument(symbol="SPY", venue="alpaca")


class _SeamExecutionClient:
    """A typed-``Order`` execution seam for the broker harness.

    Routes the engine's real typed ``Order`` straight to the tracking broker
    double (bypassing the MagicMock-stubbed alpaca request objects, whose
    fields are unintelligible)."""

    def __init__(self, broker) -> None:
        self.broker = broker

    def submit(self, order, *, now=None, cadence=None, reference_price=None):
        oid = self.broker.submit_order(order)
        return Fill(
            venue=getattr(order.instrument, "venue", None) or "alpaca",
            symbol=order.instrument.symbol,
            side=order.side,
            qty=order.quantity,
            price=100.0,
            strategy=order.strategy,
            order_id=str(getattr(oid, "id", oid or "")),
        )


class _Broker:
    """In-memory broker double: submits fills, tracks positions + cash, and
    exposes the account surface (get_all_positions / get_account) so the
    venue's account access reflects fills (broker = source of truth)."""

    def __init__(self, equity: float = 100000.0) -> None:
        self._n = 0
        self.cash = float(equity)
        self.positions: dict[str, float] = {}
        self.submitted: list[str] = []

    def _signed(self, order) -> float:
        amount = float(order.quantity)
        return amount if order.side is Side.BUY else -amount

    def submit_order(self, order) -> MagicMock:
        self._n += 1
        self.submitted.append("submit")
        signed = self._signed(order)
        sym = order.instrument.symbol
        self.positions[sym] = self.positions.get(sym, 0.0) + signed
        self.cash -= signed * 100.0
        return MagicMock(id=f"order_{self._n}")

    def get_order_by_id(self, order_id):
        return {"status": "FILLED", "filled_qty": "100", "filled_avg_price": "100.0"}

    def get_all_positions(self):
        return [
            SimpleNamespace(
                symbol=sym, qty=qty, avg_entry_price=100.0, current_price=100.0
            )
            for sym, qty in self.positions.items()
            if qty
        ]

    def get_account(self):
        acct = MagicMock()
        acct.cash = str(self.cash)
        return acct

    @property
    def submit_count(self) -> int:
        return self._n


@dataclass
class DummyConfig(BaseStrategyConfig):
    """Declarative equity config for the live e2e flow (risk fields + declarations)."""

    PRE_LOAD_DAYS: int = 1
    INITIAL_CAPITAL: float = 100000.0
    MAX_CONCURRENT_POSITIONS: int = 5
    STOP_LOSS_PERCENT: float = 0.05
    TAKE_PROFIT_PERCENT: float = 0.10
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 60
    MIN_SIGNAL_CONFIDENCE: float = 0.5
    BASE_SLIPPAGE_FACTOR: float = 0.01
    DATA_DELAY: int = 0

    instruments: list = field(
        default_factory=lambda: [EquityInstrument(symbol="SPY", venue="alpaca")]
    )
    subscriptions: list = field(
        default_factory=lambda: [
            Subscription(
                instrument=EquityInstrument(symbol="SPY", venue="alpaca"),
                datatype=Datatype.BARS,
                cadence="1m",
            )
        ]
    )
    venue: str = "alpaca"


class DummyStrategy(Strategy, LiveStrategyProtocol):
    """Declarative live strategy: BUY when flat; exit when ``exit_on`` is set.

    ``decide`` is the single author body — it sizes entries from the instrument
    lot + the injected venue portfolio and evaluates the portfolio's open
    positions for a manage-pass exit when ``exit_on`` is toggled.
    """

    name = "DummyStrategy_paper"
    venue = "alpaca"

    def __init__(self, name: str = "DummyStrategy_paper") -> None:
        self.name = name
        self.config = DummyConfig()
        self.instruments = list(self.config.instruments)
        self.subscriptions = list(self.config.subscriptions)
        self.env = "paper"
        self.client_name = "paper"
        self.exit_on = False
        super().__init__()

    def decide(self, events, portfolio) -> list:
        bars = events.bars("SPY")
        if bars is None or bars.empty:
            return []
        close = float(bars["Close"].iloc[-1])
        out: list = []

        # Manage pass — exit an open position when the toggle is set.
        for pos in portfolio.open_positions(self.name):
            if self.exit_on:
                side = Side.SELL if pos.direction > 0 else Side.BUY
                out.append(
                    make_order(
                        self.instruments[0],
                        side,
                        pos.qty,
                        strategy=self.name,
                        tag="test exit",
                    )
                )

        # Signal pass — BUY when flat, sized on the instrument lot + buying power.
        if not self.exit_on and not portfolio.open_positions(self.name):
            qty = size_equity_lot(
                portfolio,
                close,
                instrument=self.instruments[0],
                buying_power_fraction=0.5,
            )
            if qty > 0:
                out.append(
                    make_order(self.instruments[0], Side.BUY, qty, strategy=self.name)
                )
        return out


def _stub_bars(now):
    """1m bars aligned to *now* (Close[-1] = 119)."""
    dates = pd.date_range(end=now.replace(tzinfo=None), periods=20, freq="1min")
    df = pd.DataFrame(
        {
            "Open": 100,
            "High": 105,
            "Low": 99,
            "Close": list(range(100, 120)),
            "Volume": 1000,
        },
        index=dates,
    )
    return df


def _build_trader(strategy: DummyStrategy) -> tuple[UnifiedTrader, _Broker, dict]:
    """Build a broker-backed trader + rewire the alpaca venue (broker account
    + deterministic bars). Returns (trader, broker, mock_data_handler)."""
    broker = _Broker()
    mock_dh = MagicMock()

    with (
        patch("quant.live.trader.load_strategies", return_value=[strategy]),
        patch("quant.live.trader.AlpacaDataHandler", return_value=mock_dh),
    ):
        trader = UnifiedTrader()

    venue = AlpacaVenue(
        clients={"paper": broker},
        data_source=mock_dh,
        strategies=[strategy],
        account=AlpacaAccount({"paper": broker}),
    )
    venue.execution_client = _SeamExecutionClient(broker)
    # The decision pipeline drives a fixed 09:30 clock, outside the venue's
    # default US-session window; force it open so orders are not gated.
    venue.allows_entry_at = lambda now: True  # type: ignore[method-assign]
    venue.is_open_at = lambda now: True  # type: ignore[method-assign]
    trader.venues = {"alpaca": venue}
    trader.venue_for = {strategy.name: venue}
    trader._strategies_by_venue = {"alpaca": [strategy]}
    return trader, broker, mock_dh


def _fresh_portfolio(trader, now):
    """Force a fresh broker-account reconstruction for *now* and return it
    (a mid-tick fill is visible only on the next reconstruction)."""
    venue = trader.venues["alpaca"]
    venue.reconstruct_portfolio(now=now)
    return venue.portfolio


class TestUnifiedTraderE2E(unittest.TestCase):
    def test_e2e_flow_equity(self) -> None:
        """A declarative equity strategy runs through the live venue: the
        author body's order reaches the broker and the venue-derived account
        (broker source of truth) reflects the fill."""
        strategy = DummyStrategy()
        trader, broker, mock_dh = _build_trader(strategy)
        now = datetime.datetime.now(datetime.UTC).replace(second=0, microsecond=0)
        mock_dh.get_data.return_value = _stub_bars(now)

        trader.process_strategy(strategy, now)

        assert broker.submit_count == 1
        assert broker.positions.get("SPY", 0) > 0
        # The venue's account access reflects the broker position.
        pf = _fresh_portfolio(trader, now)
        assert len(pf.open_positions("DummyStrategy_paper")) == 1

    def test_manage_exit_flows_through_decide(self) -> None:
        """A manage-pass exit is decided in the author body, routed to the
        venue, and closes the broker position (venue account reflects it)."""
        strategy = DummyStrategy()
        trader, broker, mock_dh = _build_trader(strategy)
        now = datetime.datetime.now(datetime.UTC).replace(second=0, microsecond=0)
        mock_dh.get_data.return_value = _stub_bars(now)

        trader.process_strategy(strategy, now)  # entry
        assert broker.positions.get("SPY", 0) > 0

        # Toggle the manage exit and advance to the next due bar minute.
        strategy.exit_on = True
        now2 = now + datetime.timedelta(minutes=1)
        mock_dh.get_data.return_value = _stub_bars(now2)
        trader.process_strategy(strategy, now2)

        assert broker.positions.get("SPY", 0) == 0  # broker-side closed
        pf = _fresh_portfolio(trader, now2 + datetime.timedelta(minutes=1))
        assert pf.open_positions("DummyStrategy_paper") == []


class TestCadenceScheduling(unittest.TestCase):
    """Verify the reshaped path schedules by per-subscription cadence + dedup."""

    def test_same_closed_bar_dedup_skips_second_call(self) -> None:
        """Two ticks within the same closed 1m bar only run the body once."""
        strategy = DummyStrategy()
        trader, _broker, mock_dh = _build_trader(strategy)
        now = datetime.datetime.now(datetime.UTC).replace(second=0, microsecond=0)
        mock_dh.get_data.return_value = _stub_bars(now)
        with patch.object(strategy, "decide", wraps=strategy.decide) as spy:
            trader.process_strategy(strategy, now)
            trader.process_strategy(strategy, now + datetime.timedelta(seconds=30))
        assert spy.call_count == 1  # no-op on the repeated bar

    def test_new_closed_bar_runs_body_again(self) -> None:
        """A tick on the next closed bar runs the author body again."""
        strategy = DummyStrategy()
        trader, _broker, mock_dh = _build_trader(strategy)
        now = datetime.datetime.now(datetime.UTC).replace(second=0, microsecond=0)
        mock_dh.get_data.return_value = _stub_bars(now)
        with patch.object(strategy, "decide", wraps=strategy.decide) as spy:
            trader.process_strategy(strategy, now)
            trader.process_strategy(strategy, now + datetime.timedelta(minutes=1))
        assert spy.call_count == 2

    def test_manage_exit_fires_on_due_bar(self) -> None:
        """A manage-pass exit is decided once the subscription cadence advances
        even though the entry gate no longer produces an order (position open)."""
        strategy = DummyStrategy()
        trader, broker, mock_dh = _build_trader(strategy)
        now = datetime.datetime.now(datetime.UTC).replace(second=0, microsecond=0)
        mock_dh.get_data.return_value = _stub_bars(now)

        trader.process_strategy(strategy, now)  # entry
        assert broker.submit_count == 1

        strategy.exit_on = True
        trader.process_strategy(strategy, now + datetime.timedelta(minutes=1))
        assert broker.submit_count == 2  # the exit order reached the broker
        assert broker.positions.get("SPY", 0) == 0


if __name__ == "__main__":
    unittest.main()
