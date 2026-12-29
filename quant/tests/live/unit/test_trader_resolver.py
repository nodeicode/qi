"""Multi-venue resolution: one venue per declared id, shared by its strategies.

Covers the ``live-trading`` spec's venue-resolution requirement: same-venue
strategies share one venue instance, distinct ids become distinct concurrent
venues, an unknown id fails loudly, and each venue id owns one cached broker
handler (per-venue data sourcing).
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
    def __init__(self, name: str, venue: str, *, bars=None) -> None:
        self.name = name
        self.venue = venue
        self.config = _Cfg()
        # The handler the host injects at construction; kept on an attribute of
        # this strategy's own choosing — the base has no data slot.
        self.bars = bars
        super().__init__()

    async def fetch(self, venue, *, stop=None, run_start=None):
        """No data reads in these venue-resolution tests — yield nothing."""
        if False:  # pragma: no cover - marks this as an async generator
            yield None

    def decide(self, data, portfolio) -> list:
        return []


def _make_trader(strategies) -> UnifiedTrader:
    # A distinct handler per construction: the trader builds one handler per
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


def test_the_trader_owns_one_handler_per_data_role() -> None:
    """Data roles are the trader's, keyed by what a strategy reads — not by venue.

    Every strategy, whatever venue serves it, is composed with the same named
    handlers; the venue holds none. Stream provisioning is lazy and per read, so
    there is no basket to reconcile across venues.
    """
    a = _Strat("a_paper", "alpaca")
    b = _Strat("b_paper", "stub")
    trader = _make_trader([a, b])

    assert set(trader.data_handlers) == {"bars"}
    bars_handler = trader.data_handlers["bars"]
    assert isinstance(bars_handler, MagicMock)  # one instance, built once
    # The venue is not a data carrier in any form.
    for venue in trader.venues.values():
        assert not hasattr(venue, "data_source")
    assert trader.venue_for["a_paper"] is trader.venues["alpaca"]


def test_stop_streams_stops_every_handler_the_trader_holds() -> None:
    """Shutdown tears down every handler the trader built, whatever its role."""
    trader = _make_trader([_Strat("a_paper", "alpaca"), _Strat("b_paper", "stub")])
    quotes_handler = MagicMock()
    trader.data_handlers["quotes"] = quotes_handler

    trader._stop_streams()

    for handler in trader.data_handlers.values():
        handler.stop_streams.assert_called_once_with()
    assert trader.venue_for["b_paper"] is trader.venues["stub"]
