"""
Tests for python/trader.py — core UnifiedTrader methods (venue-orchestrator form).
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os

# N.B. alpaca is stubbed per-test by the autouse fixture in tests/live/conftest.py.
import sys
import threading
import time
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

sys.path.append(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

from quant.core import StrategyBase
from quant.live.trader import UnifiedTrader
from quant.utils.strategy_config import BaseStrategyConfig

# ---------------------------------------------------------------------------
# Minimal strategy/config fixtures
# ---------------------------------------------------------------------------


@dataclass
class CoreTestConfig(BaseStrategyConfig):
    PRE_LOAD_DAYS: int = 1
    INITIAL_CAPITAL: float = 100_000.0
    MAX_CONCURRENT_POSITIONS: int = 5
    STOP_LOSS_PERCENT: float = 0.30
    TAKE_PROFIT_PERCENT: float = 2.0
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 480
    MIN_SIGNAL_CONFIDENCE: float = 0.5
    BASE_SLIPPAGE_FACTOR: float = 0.001


@dataclass
class DeclarativeTestConfig(BaseStrategyConfig):
    PRE_LOAD_DAYS: int = 1
    INITIAL_CAPITAL: float = 100_000.0
    MAX_CONCURRENT_POSITIONS: int = 5
    STOP_LOSS_PERCENT: float = 0.30
    TAKE_PROFIT_PERCENT: float = 2.0
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 480
    MIN_SIGNAL_CONFIDENCE: float = 0.5
    BASE_SLIPPAGE_FACTOR: float = 0.001

    subscriptions: list = field(default_factory=list)


class CoreTestStrategy:
    """A minimal strategy double: records what its run was handed, then returns."""

    def __init__(self, name: str = "CoreStrategy_paper") -> None:
        self.name = name
        self.config = DeclarativeTestConfig()
        self.env = "paper"
        self.client_name = "paper"
        self.venue = "alpaca"
        # Recorded by the worker: (venue, stop_event) the run was called with.
        self.ran_with = None
        # Runs started, and the loop/thread each one ran on.
        self.runs = 0
        self.ran_on: asyncio.AbstractEventLoop | None = None
        self.ran_in: threading.Thread | None = None
        # Set once a run has begun, so a test can wait on it without sleeping.
        self.started = threading.Event()

    async def run(self, venue, *, stop=None):
        self.runs += 1
        self.ran_with = (venue, stop)
        self.ran_on = asyncio.get_running_loop()
        self.ran_in = threading.current_thread()
        self.started.set()
        return []

    def decide(self, data, portfolio) -> list:
        return []


class AwaitingTestStrategy(StrategyBase):
    """A live-shaped strategy: ``fetch`` awaits a bar its source never settles.

    It runs the real ``StrategyBase.run``, so the stop path exercised here is
    the shipping one: the run races its wait for the next frame against the
    stop event and closes ``fetch`` however the run ends, which is what runs the
    author's ``finally`` cleanup.
    """

    venue = "alpaca"

    def __init__(self, name: str = "AwaitingStrategy_paper") -> None:
        self.name = name
        self.config = DeclarativeTestConfig()
        self.env = "paper"
        self.client_name = "paper"
        self.runs = 0
        self.ran_with = None
        self.awaiting = threading.Event()
        self.cleaned_up = threading.Event()
        super().__init__()

    async def fetch(self, venue, *, stop=None, run_start=None):
        try:
            self.awaiting.set()
            # A source that settles nothing: the run waits here until its stop
            # signal wins.
            await asyncio.Event().wait()
            yield  # pragma: no cover - unreachable; marks an async generator
        finally:
            self.cleaned_up.set()

    def decide(self, data, portfolio) -> list:
        return []

    async def run(self, venue, *, stop=None, run_start=None):
        self.runs += 1
        self.ran_with = (venue, stop)
        return await super().run(venue, stop=stop, run_start=run_start)


# ---------------------------------------------------------------------------
# Factory: build a fully-mocked UnifiedTrader
# ---------------------------------------------------------------------------


def _build_trader(*strategies) -> UnifiedTrader:
    """Build a trader over the given strategy instances (external deps mocked)."""
    with (
        patch("quant.live.trader.AlpacaDataHandler", return_value=MagicMock()),
        patch("quant.live.trader.load_strategies", return_value=list(strategies)),
    ):
        return UnifiedTrader()


def _make_trader(strategy_name: str = "CoreStrategy_paper") -> UnifiedTrader:
    return _build_trader(CoreTestStrategy(strategy_name))


def _install_venue(trader, is_open_side_effect):
    """Swap the trader's real venue for a controllable session stub."""
    stub = SimpleNamespace(
        id="alpaca",
        # is_open_at consumes a per-call side_effect list (e.g. [True, KI]).
        is_open_at=MagicMock(side_effect=is_open_side_effect),
    )
    trader.venues = {"alpaca": stub}
    trader.venue_for = {s.name: stub for s in trader.strategies}
    return stub


# ===========================================================================
# Worker lifecycle — one task per strategy on the shared strategy loop
# ===========================================================================


class TestCleanupFunction(unittest.TestCase):
    """Module-level cleanup() is registered with atexit and calls logging.shutdown."""

    def test_cleanup_calls_logging_shutdown(self) -> None:
        import quant.live.trader as trader_module

        with patch("logging.shutdown") as mock_shutdown:
            trader_module.cleanup()

        mock_shutdown.assert_called_once()


class TestWorkerLifecycle(unittest.TestCase):
    """A worker is one task running the strategy's own ``run`` on its venue."""

    def setUp(self) -> None:
        self.trader = _make_trader()
        self.strategy = cast("CoreTestStrategy", self.trader.strategies[0])
        _install_venue(self.trader, [])
        self.venue = self.trader.venue_for[self.strategy.name]

    def test_start_worker_runs_strategy_on_its_venue(self) -> None:
        """The worker awaits ``strategy.run(venue, stop=...)`` once, with the
        declared venue and a stop event, as a task on the shared loop."""
        self.trader._start_worker(self.strategy.name)
        try:
            assert self.strategy.started.wait(timeout=5.0), (
                "worker must invoke strategy.run"
            )
            stop_event = self.trader._stops[self.strategy.name]
            task = self.trader._workers[self.strategy.name]
        finally:
            self.trader._stop_worker(self.strategy.name)

        venue_passed, stop = self.strategy.ran_with
        assert venue_passed is self.venue, "run receives the strategy's declared venue"
        assert isinstance(stop, threading.Event), "the run gets a stop event"
        assert stop is stop_event, "the run saw its worker's own stop event"
        assert isinstance(task, asyncio.Task), "a worker is a task, not a thread"
        assert task.get_loop() is self.strategy.ran_on, "it runs on the shared loop"
        assert self.strategy.runs == 1, "the run is awaited exactly once, not polled"
        # The trader wires the monitor hook into the strategy so its per-frame
        # spans reach the monitor plane (divergence stays visible).
        assert self.strategy._monitor_emit is self.trader._monitor_emit

    def test_stop_worker_clears_worker_bookkeeping(self) -> None:
        """Stopping a worker sets its stop event and drops both entries."""
        self.trader._start_worker(self.strategy.name)
        assert self.strategy.started.wait(timeout=5.0)
        stop_event = self.trader._stops[self.strategy.name]
        assert self.strategy.name in self.trader._workers
        self.trader._stop_worker(self.strategy.name)
        assert stop_event.is_set(), "the run's own stop event was set"
        assert self.strategy.name not in self.trader._stops
        assert self.strategy.name not in self.trader._workers


# ===========================================================================
# One loop — every strategy run is a task on the same thread
# ===========================================================================


class TestSharedLoop(unittest.TestCase):
    """Two strategies are two tasks on one loop, not two threads."""

    def test_two_strategies_share_one_loop_thread(self) -> None:
        """Both runs start on the same loop object, on the same thread."""
        first = CoreTestStrategy("FirstStrategy_paper")
        second = CoreTestStrategy("SecondStrategy_paper")
        trader = _build_trader(first, second)
        _install_venue(trader, [])
        trader._start_all_workers()
        try:
            assert first.started.wait(timeout=5.0)
            assert second.started.wait(timeout=5.0)

            assert first.ran_on is second.ran_on, "both runs share one loop"
            assert first.ran_in is second.ran_in, "and so one thread"
            assert first.ran_in is not threading.current_thread(), (
                "the runs do not take the supervisor's thread"
            )
            assert trader._workers[first.name].get_loop() is first.ran_on
            assert trader._workers[second.name].get_loop() is first.ran_on
        finally:
            trader._stop_all_workers()


# ===========================================================================
# Stopping a run blocked on its source
# ===========================================================================


class TestWorkerStop(unittest.TestCase):
    """A stopped run ends within the bound, cleans up, and is never restarted."""

    def setUp(self) -> None:
        self.strategy = AwaitingTestStrategy()
        self.trader = _build_trader(self.strategy)
        _install_venue(self.trader, [])

    def test_blocked_run_stops_within_bound_and_runs_its_cleanup(self) -> None:
        """A run waiting on a bar that never closes ends when stopped — its
        ``fetch`` finally runs — and no second run is started in its place."""
        self.trader._start_worker(self.strategy.name)
        assert self.strategy.awaiting.wait(timeout=5.0), (
            "the run should be awaiting its source"
        )

        started = time.monotonic()
        self.trader._stop_worker(self.strategy.name)
        elapsed = time.monotonic() - started

        assert elapsed < 10.0, "a blocked run must not hold the stop to its bound"
        assert self.strategy.cleaned_up.wait(timeout=1.0), (
            "the fetch finally must run when the run ends"
        )
        assert self.strategy.runs == 1, "a stopped run is never restarted"
        assert self.strategy.ran_with[1].is_set()
        assert self.strategy.name not in self.trader._stops
        assert self.strategy.name not in self.trader._workers


# ===========================================================================
# A config update applied while runs are live
# ===========================================================================


class TestConfigUpdateWhileRunning(unittest.TestCase):
    """A reconcile marshals onto the loop the runs are live on."""

    def test_update_while_running_rebuilds_workers_without_raising(self) -> None:
        keep = CoreTestStrategy("KeepStrategy_paper")
        drop = AwaitingTestStrategy("DropStrategy_paper")
        added = CoreTestStrategy("AddedStrategy_paper")
        trader = _build_trader(keep, drop)
        _install_venue(trader, [])
        trader._start_all_workers()
        try:
            assert keep.started.wait(timeout=5.0)
            assert drop.awaiting.wait(timeout=5.0)
            kept_worker = trader._workers[keep.name]

            seen: dict[str, object] = {}
            reconcile = trader._reconcile_book

            def _record(config):
                seen["thread"] = threading.current_thread()
                seen["loop"] = asyncio.get_running_loop()
                return reconcile(config)

            with (
                patch.object(trader, "_reconcile_book", side_effect=_record),
                patch(
                    "quant.live.trader.load_strategies",
                    return_value=[keep, added],
                ),
            ):
                trader._apply_config_update(
                    {
                        "strategies": [
                            {"name": "KeepStrategy", "config": {}},
                            {"name": "AddedStrategy", "config": {}},
                        ]
                    }
                )

            assert seen["loop"] is keep.ran_on, (
                "the update ran on the loop the runs live on"
            )
            assert seen["thread"] is not threading.current_thread(), (
                "a supervisor-side update is marshaled, not run inline"
            )
            names = {s.name for s in trader.strategies}
            assert keep.name in names
            assert drop.name not in names
            assert drop.name not in trader._stops
            assert drop.name not in trader._workers
            # The stop was applied on the loop, so the run ends on its next
            # pass there rather than before this call returns.
            assert drop.cleaned_up.wait(timeout=5.0), (
                "the removed run ended and its fetch cleaned up"
            )
            assert trader._workers[keep.name] is kept_worker, (
                "a kept run is not restarted"
            )
            assert added.started.wait(timeout=5.0), (
                "the added strategy's run was started"
            )
            assert trader._workers[added.name].get_loop() is keep.ran_on
        finally:
            trader._stop_all_workers()


# ===========================================================================
# UnifiedTrader.run() — supervisor loop (no shared strategy tick)
# ===========================================================================


class TestTraderRun(unittest.TestCase):
    """The supervisor boots workers/streams, polls config, and stops cleanly."""

    def setUp(self) -> None:
        self.trader = _make_trader()

    def _stop_via_keyboard(self) -> None:
        """End the supervisor on its first stop-wait (no real 30s sleep)."""
        self.trader._stop.wait = MagicMock(  # type: ignore[assignment]
            side_effect=KeyboardInterrupt
        )

    def test_run_boots_streams_and_workers_then_stops_them(self) -> None:
        """run() starts live streams + per-strategy workers once, then tears
        both down on shutdown — the supervisor never ticks a strategy itself."""
        with (
            patch.object(self.trader.config_sync, "poll", return_value=None),
            patch.object(self.trader, "_start_all_workers") as start_all,
            patch.object(self.trader, "_stop_all_workers") as stop_all,
            patch.object(self.trader, "_stop_streams") as stop_streams,
        ):
            self._stop_via_keyboard()
            self.trader.run()

        start_all.assert_called_once()
        stop_all.assert_called_once()
        stop_streams.assert_called_once()

    def test_run_config_update_applied_when_poll_returns_cfg(self) -> None:
        """A config poll that returns a payload is applied to the book."""
        new_cfg = {"strategies": []}
        with (
            patch.object(self.trader.config_sync, "poll", return_value=new_cfg),
            patch.object(self.trader, "_apply_config_update") as mock_apply,
            patch.object(self.trader, "_start_all_workers"),
            patch.object(self.trader, "_stop_all_workers"),
            patch.object(self.trader, "_stop_streams"),
        ):
            self._stop_via_keyboard()
            self.trader.run()

        mock_apply.assert_called_once_with(new_cfg)

    def test_run_no_strategies_is_a_noop_supervisor(self) -> None:
        """An empty strategy book still boots/tears down cleanly — nothing to
        dispatch because the strategies drive themselves."""
        self.trader.strategies = []
        self.trader._strategies_by_venue = {}
        with (
            patch.object(self.trader.config_sync, "poll", return_value=None),
            patch.object(self.trader, "_start_all_workers") as start_all,
            patch.object(self.trader, "_stop_all_workers"),
            patch.object(self.trader, "_stop_streams"),
        ):
            self._stop_via_keyboard()
            self.trader.run()

        start_all.assert_called_once()  # no strategies -> no worker tasks

    def test_run_poll_exception_is_caught_and_loop_continues(self) -> None:
        """A failing config poll is logged; the supervisor survives to the
        next iteration (and still shuts workers/streams down on exit)."""
        self.trader.logger = MagicMock()
        self.trader._stop.wait = MagicMock(  # type: ignore[assignment]
            side_effect=[None, KeyboardInterrupt()]
        )
        with (
            patch.object(
                self.trader.config_sync, "poll", side_effect=RuntimeError("boom")
            ) as mock_poll,
            patch.object(self.trader, "_start_all_workers"),
            patch.object(self.trader, "_stop_all_workers") as stop_all,
            patch.object(self.trader, "_stop_streams"),
        ):
            self.trader.run()

        assert mock_poll.call_count >= 1
        stop_all.assert_called_once()


# ===========================================================================
# Monitor wiring (emit hook stubbed via conftest.mock_monitor)
# ===========================================================================


def test_trader_starts_monitor_and_wires_emit(mock_monitor):
    """UnifiedTrader wires the optional emit hook (no sidecar required)."""
    trader = _make_trader("CoreStrategy_paper")

    assert trader._monitor_enabled is True
    assert trader._monitor_emit is mock_monitor


def test_trader_configures_telemetry_in_one_call(request):
    """Boot configures every signal once, bridging both telemetry loggers."""
    trader = _make_trader("CoreStrategy_paper")

    configure = request.node.monitor_configure
    configure.assert_called_once()
    loggers = configure.call_args.kwargs["loggers"]
    assert trader.logger in loggers
    assert logging.getLogger(StrategyBase.__module__) in loggers


def test_trader_monitor_off_switch_skips_telemetry(monkeypatch, request):
    """``MONITOR=0`` is the hard off switch: nothing is configured at all."""
    monkeypatch.setenv("MONITOR", "0")
    trader = _make_trader("CoreStrategy_paper")

    assert trader._monitor_enabled is False
    assert trader._monitor_emit is None
    request.node.monitor_configure.assert_not_called()


def test_trader_run_emits_no_supervisor_telemetry(mock_monitor):
    """The supervisor loop emits nothing of its own — strategy cadence and
    telemetry are owned by each strategy's own run worker, so a monitor that
    sees no rows knows the supervisors are quiet, not that the trader is idle
    in a way worth an empty heartbeat metric."""
    from tests.live.conftest import emitted_events

    trader = _make_trader("CoreStrategy_paper")
    _install_venue(trader, [])
    mock_monitor.reset_mock()
    trader._stop.wait = MagicMock(  # type: ignore[assignment]
        side_effect=KeyboardInterrupt
    )

    with (
        patch.object(trader.config_sync, "poll", return_value=None),
        patch.object(trader, "_start_all_workers"),
        patch.object(trader, "_stop_all_workers"),
        patch.object(trader, "_stop_streams"),
    ):
        trader.run()

    assert emitted_events(mock_monitor) == []


# ===========================================================================
# Config boot — a failed first poll is loud, never a silent zero-book
# ===========================================================================


def test_first_poll_failure_logs_prominent_boot_error(tmp_path, caplog) -> None:
    """A configured backend whose first poll yields no usable payload logs a
    prominent boot ERROR naming the backend + payload problem.
    """
    bad = tmp_path / "strategies_config.json"
    bad.write_text("{ this is not json", encoding="utf-8")
    with (
        patch.dict(
            os.environ,
            {"QI_CONFIG_BACKEND": "file", "QI_CONFIG_FILE": str(bad)},
        ),
        patch("quant.live.trader.AlpacaDataHandler", return_value=MagicMock()),
        patch("quant.live.trader.load_strategies", return_value=[]),
        caplog.at_level(logging.ERROR, logger="quant.live.trader"),
    ):
        trader = UnifiedTrader()

    assert trader.strategies == []
    messages = " | ".join(r.message for r in caplog.records)
    assert "BOOT" in messages
    assert "file" in messages  # names the backend
    assert "payload" in messages  # names the payload problem


if __name__ == "__main__":
    unittest.main()
