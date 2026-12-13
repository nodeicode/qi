"""Foundational parity: the broker-backed strategy-owned run path is deterministic.

Proves the LIVE strategy-owned pipeline (the same ``StrategyBase.run`` the thin
``UnifiedTrader`` supervises, driven here against a **mocked Alpaca broker** —
no keys, no network) is deterministic: the same inputs yield the same decision
sequence, the same broker orders, and the same Portfolio state, every run.

This is the live-side half of the Qi parity guarantee: the capstone
``test_all_primitives_parity`` proves the live *venue* path matches the backtest
golden; this test pins the *broker-backed live path* itself (venue → execution
client → fill → Portfolio → live book) as a deterministic, repeatable surface on
every change/commit (`uv run test` → CI).

The mocked broker exposes the identical ``TradingClient`` surface prod uses and
returns deterministic fills, so the decision → order → fill → Portfolio → live
book loop is fully exercised offline.
"""

from __future__ import annotations

import asyncio
import datetime
import json
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pandas as pd

from quant.data import Feed
from quant.instruments import EquityInstrument
from quant.live.trader import UnifiedTrader
from quant.order import make_order
from quant.portfolio import Fill, Side
from quant.strategies.base import Strategy
from quant.strategies.sizing import size_equity_lot
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue import AlpacaVenue
from quant.venue.alpaca import AlpacaAccount


class _SeamExecutionClient:
    """A typed-``Order`` execution seam for the broker harness.

    Routes the strategy's real typed ``Order`` straight to the tracking broker
    double so the broker records real symbols/qtys and the venue's account
    access reflects them."""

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


_SPY = EquityInstrument(symbol="SPY", venue="alpaca")


@dataclass
class _Cfg(BaseStrategyConfig):
    """Deterministic 1m equity config for the broker-backed parity driver."""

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

    instruments: list = field(default_factory=lambda: [_SPY])
    feeds: list = field(
        default_factory=lambda: [Feed(symbol="SPY", venue="alpaca", cadence="1m")]
    )
    venue: str = "alpaca"


class _Strat(Strategy):
    """BUY-once-while-flat: guarantees at least one decision per fresh run.

    ``fetch`` publishes the just-closed 1m window; ``decide`` sizes a BUY from
    the instrument lot + the injected venue portfolio when flat. Runs the same
    ``StrategyBase.run`` path the live supervisor invokes."""

    name = "parity_paper"
    venue = "alpaca"

    def __init__(self) -> None:
        self.config = _Cfg()
        self.instruments = list(self.config.instruments)
        self.feeds = list(self.config.feeds)
        self.env = "paper"
        self.client_name = "paper"
        super().__init__()

    def fetch(self, now, venue) -> None:
        data_source = getattr(venue, "data_source", None)
        for feed in self.feeds:
            boundary = self.next_closed(feed, now)
            if boundary is None:
                continue
            start = boundary - pd.Timedelta(days=3)
            window = data_source.get_data(feed, start, boundary)
            self.publish(feed, window, now=now)
            self.advance_closed(feed, boundary)

    def decide(self, data, portfolio) -> list:
        bars = data if isinstance(data, pd.DataFrame) else pd.DataFrame()
        if bars.empty:
            return []
        close = float(bars["Close"].iloc[-1])
        if not portfolio.open_positions(self.name):
            qty = size_equity_lot(
                portfolio,
                close,
                instrument=self.instruments[0],
                buying_power_fraction=0.5,
            )
            if qty > 0:
                return [
                    make_order(self.instruments[0], Side.BUY, qty, strategy=self.name)
                ]
        return []


class _Broker:
    """An in-memory Alpaca ``TradingClient`` double with deterministic fills."""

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


def _bars(now: datetime.datetime) -> pd.DataFrame:
    """Deterministic 1m bars aligned to *now* (Close[-1] = 119)."""
    dates = pd.date_range(end=now.replace(tzinfo=None), periods=20, freq="1min")
    return pd.DataFrame(
        {
            "Open": 100,
            "High": 105,
            "Low": 99,
            "Close": list(range(100, 120)),
            "Volume": 1000,
        },
        index=dates,
    )


def _build_broker_trader():
    """Build a broker-backed ``UnifiedTrader`` against a fresh mocked broker.

    The ``alpaca`` venue is wired to the mocked broker account (venue-owned
    account access) + the deterministic bar handler. The strategy's own run
    path is the driver (the trader supervises the loop in prod)."""
    broker = _Broker()
    mock_dh = MagicMock()
    strategy = _Strat()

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
    # The mocked-broker test drives the decision pipeline at a fixed 09:30
    # clock, outside the venue's default US-session window; force it open so
    # orders are not gated (the default-hours gate is exercised elsewhere).
    venue.allows_entry_at = lambda now: True  # type: ignore[method-assign]
    venue.is_open_at = lambda now: True  # type: ignore[method-assign]
    trader.venues = {"alpaca": venue}
    trader.venue_for = {strategy.name: venue}
    trader._strategies_by_venue = {"alpaca": [strategy]}

    def service_data(now):
        df = _bars(now)
        mock_dh.get_historical_data.return_value = df
        mock_dh.get_data.return_value = df

    return trader, strategy, broker, venue, service_data


# A fixed start so two determinism runs seed the *identical* delivery clock
# (wall clock would make the decision-record timestamps drift run-to-run).
_FIXED_NOW = datetime.datetime(2024, 1, 2, 9, 30)


def _run_once() -> tuple[list[dict], int, dict]:
    """Drive the broker-backed strategy-owned path across two due ticks; return
    a stable serialization of its decision record + broker orders + portfolio
    state. The account is the venue-derived portfolio torn from broker state."""
    _trader, strategy, broker, venue, service_data = _build_broker_trader()
    now = _FIXED_NOW
    service_data(now)
    asyncio.run(strategy.run(venue, [now]))
    now2 = now + datetime.timedelta(minutes=1)
    service_data(now2)
    asyncio.run(strategy.run(venue, [now2]))

    records = [
        {
            "feed": sorted([list(k) for k in r["feed"]]),
            "decisions": [
                json.loads(json.dumps(d, default=str)) for d in r["decisions"]
            ],
        }
        for r in strategy.records
    ]
    pf = venue.portfolio
    state = {
        "records": records,
        "broker_submits": broker.submit_count,
        "open_positions": (len(pf.open_positions()) if pf else 0),
        "portfolio_closed": (pf.metrics({}).get("closed_positions", 0) if pf else 0),
    }
    return state, broker.submit_count, records


def test_broker_backed_trader_executes_and_updates_portfolio():
    """The mocked broker is exercised and fills feed the Portfolio/live book."""
    state, submits, _ = _run_once()
    assert submits >= 1, "the broker-backed run path must submit at least one order"
    assert any(d["decisions"] for d in state["records"]), "it must decide"
    # The deterministic BUY entry opens a position (nothing closes in 2 ticks),
    # so the live position book must mirror the just-entered fill.
    assert state["portfolio_closed"] == 0, "no exits within the two-tick window"
    assert state["open_positions"], "the live position book must mirror the Portfolio"


def test_broker_backed_trader_is_deterministic_across_runs():
    """Two identically-seeded broker-backed runs produce byte-identical output.

    This is the foundational parity property: same inputs → same decisions,
    same broker orders, same Portfolio, on every run and every commit."""
    a, _a_sub, _a_rec = _run_once()
    b, _b_sub, _b_rec = _run_once()
    assert a == b, "broker-backed strategy-owned run must be deterministic"
