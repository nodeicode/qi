"""
Tests for python/trader.py — core UnifiedTrader methods (venue-orchestrator form).
"""

from __future__ import annotations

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
    def __init__(self, name: str = "CoreStrategy_paper") -> None:
        self.name = name
        self.config = DeclarativeTestConfig()
        self.env = "paper"
        self.client_name = "paper"
        self.venue = "alpaca"
        # Recorded by the worker: (venue, stop_event) the run was called with.
        self.ran_with = None

    async def run(self, venue, *, stop=None):
        self.ran_with = (venue, stop)
        return []

    def decide(self, data, portfolio) -> list:
        return []


# ---------------------------------------------------------------------------
# Factory: build a fully-mocked UnifiedTrader
# ---------------------------------------------------------------------------


def _make_trader(strategy_name: str = "CoreStrategy_paper") -> UnifiedTrader:
    strategy = CoreTestStrategy(strategy_name)
    with (
        patch("quant.live.trader.AlpacaDataHandler", return_value=MagicMock()),
        patch("quant.live.trader.load_strategies", return_value=[strategy]),
    ):
        trader = UnifiedTrader()
    return trader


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
# Worker lifecycle — one asyncio.run(strategy.run(venue, stop)) per strategy
# ===========================================================================


class TestCleanupFunction(unittest.TestCase):
    """Module-level cleanup() is registered with atexit and calls logging.shutdown."""

    def test_cleanup_calls_logging_shutdown(self) -> None:
        import quant.live.trader as trader_module

        with patch("logging.shutdown") as mock_shutdown:
            trader_module.cleanup()

        mock_shutdown.assert_called_once()


class TestWorkerLifecycle(unittest.TestCase):
    """Worker threads run the strategy's own ``run`` on its venue."""

    def setUp(self) -> None:
        self.trader = _make_trader()
        self.strategy = cast("CoreTestStrategy", self.trader.strategies[0])
        _install_venue(self.trader, [])
        self.venue = self.trader.venue_for[self.strategy.name]

    def test_start_worker_runs_strategy_on_its_venue(self) -> None:
        """The worker calls ``strategy.run(venue, stop=...)`` with the declared
        venue and a stop event, and the run's frames come back as records."""
        self.trader._start_worker(self.strategy.name)
        try:
            deadline = time.time() + 2.0
            while self.strategy.ran_with is None and time.time() < deadline:
                time.sleep(0.01)
            stop_event = self.trader._stops[self.strategy.name]
        finally:
            self.trader._stop_worker(self.strategy.name)

        assert self.strategy.ran_with is not None, "worker must invoke strategy.run"
        venue_passed, stop = self.strategy.ran_with
        assert venue_passed is self.venue, "run receives the strategy's declared venue"
        assert isinstance(stop, threading.Event), "the run gets a stop event"
        assert stop is stop_event, "the run saw its worker's own stop event"
        # The trader wires the monitor hook into the strategy so its per-frame
        # spans reach the monitor plane (divergence stays visible).
        assert self.strategy._monitor_emit is self.trader._monitor_emit

    def test_stop_worker_clears_worker_bookkeeping(self) -> None:
        """Stopping a worker removes its stop event + thread entry."""
        self.trader._start_worker(self.strategy.name)
        assert self.strategy.name in self.trader._stops
        assert self.strategy.name in self.trader._workers
        self.trader._stop_worker(self.strategy.name)
        assert self.strategy.name not in self.trader._stops
        assert self.strategy.name not in self.trader._workers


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
            patch.object(self.trader, "_reconcile_streams") as reconcile,
            patch.object(self.trader, "_start_all_workers") as start_all,
            patch.object(self.trader, "_stop_all_workers") as stop_all,
            patch.object(self.trader, "_stop_streams") as stop_streams,
        ):
            self._stop_via_keyboard()
            self.trader.run()

        reconcile.assert_called_once()
        start_all.assert_called_once()
        stop_all.assert_called_once()
        stop_streams.assert_called_once()

    def test_run_config_update_applied_when_poll_returns_cfg(self) -> None:
        """A config poll that returns a payload is applied to the book."""
        new_cfg = {"strategies": []}
        with (
            patch.object(self.trader.config_sync, "poll", return_value=new_cfg),
            patch.object(self.trader, "_apply_config_update") as mock_apply,
            patch.object(self.trader, "_reconcile_streams"),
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
            patch.object(self.trader, "_reconcile_streams"),
            patch.object(self.trader, "_start_all_workers") as start_all,
            patch.object(self.trader, "_stop_all_workers"),
            patch.object(self.trader, "_stop_streams"),
        ):
            self._stop_via_keyboard()
            self.trader.run()

        start_all.assert_called_once()  # no strategies -> no worker threads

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
            patch.object(self.trader, "_reconcile_streams"),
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
        patch.object(trader, "_reconcile_streams"),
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
