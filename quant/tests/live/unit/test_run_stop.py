"""The run owns cancellation: a blocked feed ends when the caller stops.

A live ``fetch`` awaits its handler's feed, and that await can block on a bar
that never settles. The stop event is raised from another thread and has to
reach the event loop, so the run bridges it once per pass, races each awaited
frame against it, and — when the stop wins — cancels the pending await, closes
the generator (its ``finally`` runs) and returns the records collected so far.
Nothing is left pending on the loop.
"""

from __future__ import annotations

import asyncio
import threading
import time
from typing import ClassVar

import pandas as pd

from quant.core import Delivered, StrategyBase
from quant.instruments import EquityInstrument
from quant.utils.strategy_config import BaseStrategyConfig

_SPY = EquityInstrument(symbol="SPY", venue="backtest")


def _config() -> BaseStrategyConfig:
    return BaseStrategyConfig(
        PRE_LOAD_DAYS=5,
        INITIAL_CAPITAL=100_000.0,
        MAX_CONCURRENT_POSITIONS=1,
        STOP_LOSS_PERCENT=0.05,
        TAKE_PROFIT_PERCENT=-1.0,
        USE_TRAIL_LOSS=False,
        MAX_HOLDING_MINUTES=60,
        MIN_SIGNAL_CONFIDENCE=0.0,
        BASE_SLIPPAGE_FACTOR=0.0,
        instruments=[_SPY],
        venue="backtest",
    )


class _BlockedFeed(StrategyBase):
    """Dispatches one frame, then awaits a bar that never settles."""

    name: ClassVar[str] = "blocked_feed"
    venue: ClassVar[str] = "backtest"

    def __init__(self) -> None:
        super().__init__(_config())
        self.feed_closed = False

    async def fetch(self, venue, *, stop=None, run_start=None):
        try:
            yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 15:00"), "1h")
            await asyncio.Event().wait()
        finally:
            self.feed_closed = True

    def decide(self, data: object, portfolio: object) -> list:
        return []


class _TwoFrameFeed(_BlockedFeed):
    """A bounded feed: two frames, then the source is exhausted."""

    name: ClassVar[str] = "two_frame_feed"

    async def fetch(self, venue, *, stop=None, run_start=None):
        try:
            yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 15:00"), "1h")
            yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 16:00"), "1h")
        finally:
            self.feed_closed = True


class _StubVenue:
    """Enough venue for dispatch: no session calendar, no account, no client."""

    id = "backtest"


def _pending_tasks() -> list[asyncio.Task]:
    current = asyncio.current_task()
    return [task for task in asyncio.all_tasks() if task is not current]


def test_run_ends_a_feed_blocked_on_the_next_frame_when_stopped() -> None:
    async def _scenario() -> tuple[list[dict], float]:
        strategy = _BlockedFeed()
        stop = threading.Event()
        # The stop is raised from another thread, as the trader's shutdown does.
        threading.Timer(0.05, stop.set).start()

        started = time.monotonic()
        records = await asyncio.wait_for(
            strategy.run(_StubVenue(), stop=stop), timeout=2.0
        )
        elapsed = time.monotonic() - started
        assert strategy.feed_closed, "the feed generator's finally must run"
        assert _pending_tasks() == [], "the cancelled frame await leaves no task behind"
        return records, elapsed

    records, elapsed = asyncio.run(_scenario())

    assert elapsed < 2.0, "a blocked feed must end when the stop is set"
    assert len(records) == 1, "the records collected before the stop are returned"
    assert records[0]["now"] == "2024-01-02T15:00:00"
    assert records[0]["decisions"] == []


def test_run_ends_without_dispatching_when_the_stop_is_already_set() -> None:
    async def _scenario() -> tuple[list[dict], bool]:
        strategy = _BlockedFeed()
        stop = threading.Event()
        stop.set()

        records = await asyncio.wait_for(
            strategy.run(_StubVenue(), stop=stop), timeout=2.0
        )
        assert _pending_tasks() == []
        return records, strategy.feed_closed

    records, feed_closed = asyncio.run(_scenario())

    assert records == []
    assert feed_closed


def test_run_with_a_stop_still_ends_normally_on_an_exhausted_feed() -> None:
    async def _scenario() -> tuple[list[dict], bool]:
        strategy = _TwoFrameFeed()
        stop = threading.Event()

        records = await asyncio.wait_for(
            strategy.run(_StubVenue(), stop=stop), timeout=2.0
        )
        assert _pending_tasks() == []
        return records, strategy.feed_closed

    records, feed_closed = asyncio.run(_scenario())

    assert [record["now"] for record in records] == [
        "2024-01-02T15:00:00",
        "2024-01-02T16:00:00",
    ]
    assert feed_closed


def test_run_without_a_stop_consumes_an_exhausted_feed() -> None:
    strategy = _TwoFrameFeed()

    records = asyncio.run(strategy.run(_StubVenue()))

    assert [record["now"] for record in records] == [
        "2024-01-02T15:00:00",
        "2024-01-02T16:00:00",
    ]
    assert strategy.feed_closed
