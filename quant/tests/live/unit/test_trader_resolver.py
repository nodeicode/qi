"""Multi-venue resolution: one venue per declared id, shared by its strategies.

Covers the ``live-trading`` spec's venue-resolution requirement: same-venue
strategies share one venue instance, distinct ids become distinct concurrent
venues, an unknown id fails loudly, and each venue's data source serves its own
strategies (per-venue data sourcing + stream reconcile).
"""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import MagicMock, patch

import pytest

from quant.live.trader import UnifiedTrader
from quant.strategies.base import Strategy
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue import register_venue, venue_registered


class _StubVenue:
    """A registered non-alpaca live venue double (surface + session open)."""

    id = "stub"

    def __init__(self, *, data_source=None, strategies=(), clients=None, **kw) -> None:
        self.data_source = data_source or MagicMock()
        self.execution_client = MagicMock()
        self.clients = clients or {}
        self.strategies = list(strategies)

    def is_open_at(self, now) -> bool:
        return True

    def allows_entry_at(self, now) -> bool:
        return True


@pytest.fixture(autouse=True)
def _register_stub_venue():
    if not venue_registered("stub"):
        register_venue("stub", _StubVenue)
    yield


@dataclass
class _Cfg(BaseStrategyConfig):
    PRE_LOAD_DAYS: int = 1
    INITIAL_CAPITAL: float = 100_000.0
    MAX_CONCURRENT_POSITIONS: int = 5
    STOP_LOSS_PERCENT: float = 0.30
    TAKE_PROFIT_PERCENT: float = 2.0
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 480
    MIN_SIGNAL_CONFIDENCE: float = 0.5
    BASE_SLIPPAGE_FACTOR: float = 0.001


class _Strat(Strategy):
    def __init__(self, name: str, venue: str) -> None:
        self.name = name
        self.venue = venue
        self.config = _Cfg()
        super().__init__()

    async def fetch(self, venue, *, stop=None, run_start=None):
        """No data reads in these venue-resolution tests — yield nothing."""
        if False:  # pragma: no cover - marks this as an async generator
            yield None

    def decide(self, data, portfolio) -> list:
        return []


def _make_trader(strategies) -> UnifiedTrader:
    with (
        patch("quant.live.trader.AlpacaDataHandler", return_value=MagicMock()),
        patch("quant.live.trader.load_strategies", return_value=strategies),
    ):
        return UnifiedTrader()


def test_same_venue_strategies_share_one_venue() -> None:
    a, b = _Strat("a_paper", "alpaca"), _Strat("b_paper", "alpaca")
    trader = _make_trader([a, b])
    assert set(trader.venues) == {"alpaca"}
    assert trader.venue_for["a_paper"] is trader.venue_for["b_paper"]
    assert trader._strategies_by_venue["alpaca"] == [a, b]


def test_distinct_venues_run_concurrently_no_conflict() -> None:
    a, b = _Strat("a_paper", "alpaca"), _Strat("b_paper", "stub")
    trader = _make_trader([a, b])
    assert set(trader.venues) == {"alpaca", "stub"}
    assert trader.venue_for["a_paper"] is not trader.venue_for["b_paper"]


def test_unknown_venue_fails_loudly() -> None:
    with pytest.raises(ValueError):
        _make_trader([_Strat("a_paper", "no_such_venue")])


def test_each_venue_data_source_serves_its_own_strategies() -> None:
    """reconcile_streams is driven once per distinct venue data source, over
    the union of that venue's strategies' subscriptions."""
    a = _Strat("a_paper", "alpaca")
    b = _Strat("b_paper", "stub")
    trader = _make_trader([a, b])
    alpaca_source = trader.venues["alpaca"].data_source
    stub_source = trader.venues["stub"].data_source

    trader._reconcile_streams()

    assert alpaca_source.reconcile_streams.call_count == 1
    assert stub_source.reconcile_streams.call_count == 1
    # each source only saw its own venue's strategies (a has no declared subs)
    alpaca_subs = alpaca_source.reconcile_streams.call_args[1]["subscriptions"]
    stub_subs = stub_source.reconcile_streams.call_args[1]["subscriptions"]
    assert alpaca_subs == []
    assert stub_subs == []
