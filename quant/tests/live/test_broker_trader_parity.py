"""Foundational parity: the broker-backed ``UnifiedTrader`` is deterministic.

Proves the FULL live trader (the real ``UnifiedTrader`` constructed as in prod,
but with a **mocked Alpaca broker** — no keys, no network) walks the shared
decision pipeline deterministically: the same inputs yield the same decision
sequence, the same broker orders, and the same Portfolio state, every run.

This is the live-side half of the Qi parity guarantee: the capstone
``test_all_primitives_parity`` proves the live *venue* path matches the backtest
golden; this test pins the *broker-backed trader object* itself as a
deterministic, repeatable surface on every change/commit (`uv run test` → CI).

The mocked broker exposes the identical ``TradingClient`` surface prod uses
(``get_account`` / ``submit_order`` / ``get_order_by_id``) and returns
deterministic fills, so the decision → order → fill → Portfolio → live book
loop is fully exercised offline.
"""

from __future__ import annotations

import datetime
import json
from dataclasses import dataclass, field
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from quant.data import Datatype, Subscription
from quant.instruments import EquityInstrument
from quant.live.protocols import LiveStrategyProtocol
from quant.live.trader import UnifiedTrader
from quant.order import make_order
from quant.portfolio import Side
from quant.strategies.base import Strategy
from quant.strategies.sizing import size_equity_lot
from quant.utils.strategy_config import BaseStrategyConfig
from tests.live.conftest import always_open_venue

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

    instruments: list = field(
        default_factory=lambda: [_SPY],
    )
    subscriptions: list = field(
        default_factory=lambda: [
            Subscription(instrument=_SPY, datatype=Datatype.BARS, cadence="1m")
        ],
    )


class _Strat(Strategy, LiveStrategyProtocol):
    """BUY-once-while-flat: guarantees at least one decision per fresh run."""

    name = "parity_paper"
    venue = "alpaca"

    def __init__(self) -> None:
        self.config = _Cfg()
        self.instruments = list(self.config.instruments)
        self.subscriptions = list(self.config.subscriptions)
        self.env = "paper"
        self.client_name = "paper"
        super().__init__()

    def decide(self, events, portfolio) -> list:
        bars = events.bars("SPY")
        if bars is None or bars.empty:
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

    def __init__(self, equity: str = "100000.0") -> None:
        self._n = 0
        self._equity = equity
        self.submitted: list[str] = []

    def get_account(self):
        acct = MagicMock()
        acct.equity = self._equity
        return acct

    def submit_order(self, order) -> MagicMock:
        self._n += 1
        self.submitted.append("submit")
        return MagicMock(id=f"order_{self._n}")

    def get_order_by_id(self, order_id):
        return {
            "status": "FILLED",
            "filled_qty": "100",
            "filled_avg_price": "100.0",
        }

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

    ``AlpacaDataHandler``, ``MarketSchedule``, state load, strategy loading,
    and the venue resolution are all stubbed (the same seams prod uses, but
    with deterministic doubles) so the trader constructs exactly as in
    production yet touches no network or credentials.
    """
    broker = _Broker()
    mock_dh = MagicMock()
    mock_dh.clients = {"paper": broker, "prod": broker}
    mock_dh.get_account.return_value.equity = broker._equity

    strategy = _Strat()

    with (
        patch("quant.live.trader.load_state", return_value={}),
        patch(
            "quant.live.trader.venue_by_name",
            side_effect=lambda *a, **k: always_open_venue(),
        ),
        patch("quant.live.trader.MarketSchedule"),
        patch("quant.live.trader.load_strategies", return_value=[strategy]),
        patch("quant.live.trader.AlpacaDataHandler", return_value=mock_dh),
    ):
        trader = UnifiedTrader()
    trader.clients = {"paper": broker}

    def service_data(now):
        df = _bars(now)
        mock_dh.get_historical_data.return_value = df
        mock_dh.get_data.return_value = df

    return trader, strategy, broker, service_data


# A fixed start so two determinism runs seed the *identical* trader clock
# (wall clock would make the transcript timestamps drift run-to-run).
_FIXED_NOW = datetime.datetime(2024, 1, 2, 9, 30)


def _run_once() -> tuple[list[dict], int, dict]:
    """Drive the broker-backed trader across two due ticks; return a stable
    serialization of its decision transcript + broker orders + portfolio."""
    trader, strategy, broker, service_data = _build_broker_trader()
    now = _FIXED_NOW
    service_data(now)
    trader.process_strategy(strategy, now)
    now2 = now + datetime.timedelta(minutes=1)
    service_data(now2)
    trader.process_strategy(strategy, now2)

    transcript = [
        {
            "now": t["now"],
            "strategy": t["strategy"],
            "due": sorted([list(k) for k in t["due_subscriptions"]]),
            "decisions": [
                json.loads(json.dumps(d, default=str)) for d in t["decisions"]
            ],
        }
        for t in trader.engines[strategy.name].transcript
    ]
    pf = trader.portfolio
    state = {
        "transcript": transcript,
        "broker_submits": broker.submit_count,
        "open_positions": {k: len(v) for k, v in trader.active_positions.items()},
        "portfolio_closed": pf.metrics({}).get("closed_positions", 0),
    }
    return state, broker.submit_count, transcript


def test_broker_backed_trader_executes_and_updates_portfolio():
    """The mocked broker is exercised and fills feed the Portfolio/live book."""
    state, submits, _ = _run_once()
    assert submits >= 1, "the broker-backed trader must submit at least one order"
    assert any(d["decisions"] for d in state["transcript"]), "it must decide"
    # The deterministic BUY entry opens a position (nothing closes in 2 ticks),
    # so the live position book must mirror the just-entered fill.
    assert state["portfolio_closed"] == 0, "no exits within the two-tick window"
    assert state["open_positions"], "the live position book must mirror the Portfolio"


def test_broker_backed_trader_is_deterministic_across_runs():
    """Two identically-seeded broker-backed runs produce byte-identical output.

    This is the foundational parity property: same inputs → same decisions,
    same broker orders, same Portfolio, on every run and every commit.
    """
    a, _a_sub, _a_tr = _run_once()
    b, _b_sub, _b_tr = _run_once()
    assert a == b, "broker-backed UnifiedTrader must be deterministic"
