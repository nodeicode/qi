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

import asyncio
import datetime
import json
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

# Discovery window for the deterministic get_data grid (the venue trims every
# read to the bars it holds).
_PROBE_START = pd.Timestamp("2000-01-01")
_PROBE_END = pd.Timestamp("2030-12-31")


class _SeamExecutionClient:
    """A typed-``Order`` execution seam for the broker harness.

    Routes the engine's real typed ``Order`` straight to the tracking broker
    double (bypassing the MagicMock-stubbed alpaca request objects, whose
    fields are unintelligible), so the broker records real symbols/qtys and the
    venue's account access reflects them.
    """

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

    instruments: list = field(
        default_factory=lambda: [_SPY],
    )
    subscriptions: list = field(default_factory=lambda: [(_SPY, "bars", "1m")])


class _Strat(StrategyBase):
    """BUY-once-while-flat: guarantees at least one decision per fresh run."""

    name = "parity_paper"
    venue = "alpaca"

    def __init__(self) -> None:
        self.config = _Cfg()
        self.instruments = list(self.config.instruments)
        # The bar handler the trader binds before the run — this strategy's own
        # attribute; the base class carries no data slot.
        self.bars: Any = None
        self.env = "paper"
        self.client_name = "paper"
        super().__init__()

    def bind_data(self, source: Any) -> None:
        """Attach the bar handler the trader resolved for this venue id."""
        self.bars = source

    async def fetch(self, venue: Any, *, stop=None, run_start=None):
        """Replay the bound handler's ``(SPY, bars, 1m)`` grid — the same
        handler-driven walk the backtest fetch uses."""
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
    """An in-memory Alpaca ``TradingClient`` double with deterministic fills.

    Tracks the opened position (per symbol) and cash so the venue's account
    access (``AlpacaAccount.read``) reflects fills — the broker account is the
    source of truth for live state, and this double simulates that surface.
    """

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
        # Deterministic full fill at $100 — the broker prints the position/cash.
        signed = self._signed(order)
        sym = order.instrument.symbol
        self.positions[sym] = self.positions.get(sym, 0.0) + signed
        self.cash -= signed * 100.0
        return MagicMock(id=f"order_{self._n}")

    def get_order_by_id(self, order_id):
        return {
            "status": "FILLED",
            "filled_qty": "100",
            "filled_avg_price": "100.0",
        }

    def get_all_positions(self):
        return [
            SimpleNamespace(
                symbol=sym,
                qty=qty,
                avg_entry_price=100.0,
                current_price=100.0,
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

    Strategy loading + the data handler are stubbed so the trader constructs
    as in production (no network/credentials); the ``alpaca`` venue is then
    re-wired to the mocked broker account (venue-owned auth + account access),
    while the strategy keeps the deterministic bar handler the trader bound
    as its data source.
    """
    broker = _Broker()
    mock_dh = MagicMock()
    strategy = _Strat()

    with (
        patch("quant.live.trader.load_strategies", return_value=[strategy]),
        patch("quant.live.trader.AlpacaDataHandler", return_value=mock_dh),
    ):
        trader = UnifiedTrader()

    # Rewire the alpaca venue: broker-backed clients + account access (broker
    # positions/cash). The strategy already holds its bar handler, bound by the
    # trader above; the venue serves no data.
    venue = AlpacaVenue(
        clients={"paper": broker},
        strategies=[strategy],
        account=AlpacaAccount({"paper": broker}),
    )
    assert strategy.bars is mock_dh  # the trader's per-venue source injection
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

    return trader, strategy, broker, service_data


# A fixed start so two determinism runs seed the *identical* trader clock
# (wall clock would make the transcript timestamps drift run-to-run).
_FIXED_NOW = datetime.datetime(2024, 1, 2, 9, 30)


def _run_once() -> tuple[dict, int, list[dict]]:
    """Drive the broker-backed trader's strategy run; return a stable
    serialization of its decision records + broker orders + portfolio state.
    The account is the venue-derived portfolio torn from broker state."""
    trader, strategy, broker, service_data = _build_broker_trader()
    service_data(_FIXED_NOW)
    venue = trader.venue_for[strategy.name]
    records = asyncio.run(strategy.run(venue))

    transcript = [
        {
            "now": t["now"],
            "decisions": [
                json.loads(json.dumps(d, default=str)) for d in t["decisions"]
            ],
        }
        for t in records
    ]
    pf = trader.venues["alpaca"].portfolio
    state = {
        "transcript": transcript,
        "broker_submits": broker.submit_count,
        "open_positions": (len(pf.open_positions()) if pf else 0),
        "portfolio_closed": (pf.metrics({}).get("closed_positions", 0) if pf else 0),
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
