import asyncio
import datetime
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pandas as pd

from quant.core import Delivered, StrategyBase
from quant.instruments import EquityInstrument
from quant.live.trader import UnifiedTrader
from quant.order import make_order
from quant.portfolio import Fill, Side
from quant.strategies.sizing import size_equity_lot
from quant.utils.strategy_config import BaseStrategyConfig
from quant.utils.time import closed_bar_asof
from quant.venue import AlpacaVenue
from quant.venue.alpaca import AlpacaAccount

# Alpaca is stubbed per-test by the autouse fixture in tests/live/conftest.py.

_SPY = EquityInstrument(symbol="SPY", venue="alpaca")

# Discovery window for the deterministic get_data grid (the venue trims every
# read to the bars it holds).
_PROBE_START = pd.Timestamp("2000-01-01")
_PROBE_END = pd.Timestamp("2030-12-31")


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
    venue: str = "alpaca"


class DummyStrategy(StrategyBase):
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
        # The bar handler the host binds before the run — this strategy's own
        # attribute; the base class carries no data slot.
        self.bars: Any = None
        self.env = "paper"
        self.client_name = "paper"
        self.exit_on = False
        super().__init__()

    def bind_data(self, source: Any) -> None:
        """Attach the bar handler the trader resolved for this venue id."""
        self.bars = source

    async def fetch(self, venue: Any, *, stop=None, run_start=None):
        """Replay the bound handler's ``(SPY, bars, 1m)`` grid — the same
        handler-driven walk the backtest fetch uses, so live and backtest
        read identically."""
        instrument = self.config.instruments[0]
        grid = self.bars.get_data(instrument, "bars", "1m", _PROBE_START, _PROBE_END)
        if grid is None or grid.empty:
            return
        for ts in grid.sort_index().index:
            closed = closed_bar_asof(ts, "1m")
            window = self.bars.get_data(
                instrument, "bars", "1m", closed - pd.Timedelta(days=1), closed
            )
            yield Delivered(window, ts, "1m")

    def decide(self, data, portfolio) -> list:
        bars = data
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


def _build_trader(
    strategy: DummyStrategy,
) -> tuple[UnifiedTrader, _Broker, MagicMock]:
    """Build a broker-backed trader + rewire the alpaca venue to the broker
    account. Returns (trader, broker, mock_data_handler) — the strategy keeps
    the deterministic handler the trader bound as its bar handler."""
    broker = _Broker()
    mock_dh = MagicMock()

    with (
        patch("quant.live.trader.load_strategies", return_value=[strategy]),
        patch("quant.live.trader.AlpacaDataHandler", return_value=mock_dh),
    ):
        trader = UnifiedTrader()

    venue = AlpacaVenue(
        clients={"paper": broker},
        strategies=[strategy],
        account=AlpacaAccount({"paper": broker}),
    )
    assert strategy.bars is mock_dh  # injected by the trader, per venue id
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

        venue = trader.venue_for[strategy.name]
        asyncio.run(strategy.run(venue))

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
        venue = trader.venue_for[strategy.name]

        asyncio.run(strategy.run(venue))  # entry
        assert broker.positions.get("SPY", 0) > 0

        # Toggle the manage exit and advance to the next due bar minute.
        strategy.exit_on = True
        now2 = now + datetime.timedelta(minutes=1)
        mock_dh.get_data.return_value = _stub_bars(now2)
        asyncio.run(strategy.run(venue))  # exit pass

        assert broker.positions.get("SPY", 0) == 0  # broker-side closed
        pf = _fresh_portfolio(trader, now2 + datetime.timedelta(minutes=1))
        assert pf.open_positions("DummyStrategy_paper") == []


if __name__ == "__main__":
    unittest.main()
