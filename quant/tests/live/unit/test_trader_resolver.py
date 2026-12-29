"""Multi-venue resolution: one venue per declared id, shared by its strategies.

Covers the ``live-trading`` spec's venue-resolution requirement: same-venue
strategies share one venue instance, distinct ids become distinct concurrent
venues, an unknown id fails loudly, and each venue id's data source is the one
bound to its own strategies (per-venue data sourcing).
"""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import MagicMock, patch

import pytest

from quant.core import StrategyBase
from quant.live.trader import UnifiedTrader
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue import register_venue, venue_registered


class _StubVenue:
    """A registered non-alpaca live venue double (surface + session open)."""

    id = "stub"

    def __init__(self, *, strategies=(), clients=None, **kw) -> None:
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


class _Strat(StrategyBase):
    def __init__(self, name: str, venue: str) -> None:
        self.name = name
        self.venue = venue
        self.config = _Cfg()
        # The source the trader binds; kept on an attribute of this strategy's
        # own choosing — the base has no data slot.
        self.source = None
        super().__init__()

    def bind_data(self, source) -> None:
        self.source = source

    async def fetch(self, venue, *, stop=None, run_start=None):
        """No data reads in these venue-resolution tests — yield nothing."""
        if False:  # pragma: no cover - marks this as an async generator
            yield None

    def decide(self, data, portfolio) -> list:
        return []


def _make_trader(strategies) -> UnifiedTrader:
    # A distinct handler per construction: the trader builds one data source per
    # venue id, so a single shared return value would hide that.
    with (
        patch(
            "quant.live.trader.AlpacaDataHandler", side_effect=lambda **kw: MagicMock()
        ),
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


def test_each_venue_serves_its_strategies_its_own_data_source() -> None:
    """One venue per registered id, each with its own bound data source.

    The trader owns one source per venue id and binds it to that venue's
    strategies; the venue holds none. Stream provisioning is lazy and per read,
    so there is no basket to reconcile across venues.
    """
    a = _Strat("a_paper", "alpaca")
    b = _Strat("b_paper", "stub")
    trader = _make_trader([a, b])

    assert trader._data_sources["alpaca"] is not trader._data_sources["stub"]
    assert a.source is trader._data_sources["alpaca"]
    assert b.source is trader._data_sources["stub"]
    # The venue is not a data carrier in any form.
    for venue in trader.venues.values():
        assert not hasattr(venue, "data_source")
    assert trader.venue_for["a_paper"] is trader.venues["alpaca"]
    assert trader.venue_for["b_paper"] is trader.venues["stub"]
