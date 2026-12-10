"""
Tests for python/trader.py — core UnifiedTrader methods (venue-orchestrator form).
"""

from __future__ import annotations

import datetime
import logging
import os

# N.B. alpaca is stubbed per-test by the autouse fixture in tests/live/conftest.py.
import sys
import time
import unittest
from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, patch

sys.path.append(
    os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
)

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

    def decide(self, events, portfolio) -> list:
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
# process_strategy + scheduling
# ===========================================================================


class TestCleanupFunction(unittest.TestCase):
    """Module-level cleanup() is registered with atexit and calls logging.shutdown."""

    def test_cleanup_calls_logging_shutdown(self) -> None:
        import quant.live.trader as trader_module

        with patch("logging.shutdown") as mock_shutdown:
            trader_module.cleanup()

        mock_shutdown.assert_called_once()


class TestProcessStrategy(unittest.TestCase):
    def test_dispatch_through_strategy_venue(self) -> None:
        """process_strategy hands the strategy's venue to its engine (UTC-naive now)."""
        trader = _make_trader()
        stub = _install_venue(trader, [])
        with patch.object(
            trader.engines["CoreStrategy_paper"], "process_strategy"
        ) as mp:
            trader.process_strategy(
                trader.strategies[0], datetime.datetime.now(datetime.UTC)
            )
        mp.assert_called_once()
        args = mp.call_args[0]
        assert args[2] is stub


# ===========================================================================
# UnifiedTrader.run() — main loop branches against the venue session
# ===========================================================================


class TestTraderRun(unittest.TestCase):
    """Exercise every branch in UnifiedTrader.run() without real I/O."""

    def setUp(self) -> None:
        self.trader = _make_trader()

    def test_run_market_closed_sleeps_60(self) -> None:
        """All venues closed → sleep(60) + continue.
        Second iteration raises KeyboardInterrupt to exit the loop."""
        _install_venue(self.trader, [False, KeyboardInterrupt()])
        with patch("quant.live.trader.time") as mock_time:
            self.trader.run()

        mock_time.sleep.assert_any_call(60)

    def test_run_config_update_applied_when_poll_returns_cfg(self) -> None:
        """poll() returning a config dict → _apply_config_update is called."""
        new_cfg = {"strategies": []}
        _install_venue(self.trader, [True, KeyboardInterrupt()])
        with (
            patch.object(self.trader.config_sync, "poll", return_value=new_cfg),
            patch.object(self.trader, "_apply_config_update") as mock_apply,
            patch("quant.live.trader.time"),
        ):
            self.trader.run()

        mock_apply.assert_called_once_with(new_cfg)

    def test_run_no_strategies_is_a_noop_loop(self) -> None:
        """No strategies → nothing dispatched; the closed-branch sleep still
        lets the loop exit cleanly (no venues open with an empty basin)."""
        self.trader.strategies = []
        self.trader._strategies_by_venue = {}
        with (
            patch.object(self.trader.config_sync, "poll", return_value=None),
            patch.object(self.trader, "process_strategy") as mock_ps,
            patch("quant.live.trader.time") as mock_time,
        ):
            mock_time.sleep.side_effect = KeyboardInterrupt()
            self.trader.run()

        mock_ps.assert_not_called()

    def test_run_strategies_executed_via_venues(self) -> None:
        """With strategies on an open venue, process_strategy is dispatched."""
        _install_venue(self.trader, [True, KeyboardInterrupt()])
        with (
            patch.object(self.trader.config_sync, "poll", return_value=None),
            patch.object(self.trader, "process_strategy") as mock_ps,
            patch("quant.live.trader.time"),
        ):
            self.trader.run()

        mock_ps.assert_called_once()

    def test_run_exception_in_loop_logs_and_sleeps_60(self) -> None:
        """Exception inside the try block → logs error + sleeps 60 seconds."""
        _install_venue(self.trader, [RuntimeError("network down"), KeyboardInterrupt()])
        with patch("quant.live.trader.time") as mock_time:
            self.trader.run()

        mock_time.sleep.assert_any_call(60)

    def test_run_future_exception_is_caught_per_future(self) -> None:
        """Per-future try/except in run() catches and logs exceptions that
        escape process_strategy (secondary safety net)."""
        _install_venue(self.trader, [True, KeyboardInterrupt()])
        mock_logger = MagicMock()
        self.trader.logger = mock_logger
        with (
            patch.object(self.trader.config_sync, "poll", return_value=None),
            patch.object(
                self.trader,
                "process_strategy",
                side_effect=RuntimeError("strategy exploded"),
            ),
            patch("quant.live.trader.time"),
        ):
            self.trader.run()  # must not raise

        mock_logger.exception.assert_called()


# ===========================================================================
# Monitor wiring (emit hook stubbed via conftest.mock_monitor)
# ===========================================================================


def test_trader_starts_monitor_and_wires_emit(mock_monitor):
    """UnifiedTrader wires the optional emit hook into engines (no sidecar)."""
    trader = _make_trader("CoreStrategy_paper")

    assert trader._monitor_enabled is True
    assert trader._monitor_emit is mock_monitor
    engine = trader.engines["CoreStrategy_paper"]
    assert engine._monitor_emit is mock_monitor


def test_trader_run_emits_heartbeat(mock_monitor):
    """Main loop emits a heartbeat each tick when the monitor is enabled."""
    from tests.live.conftest import emitted_events

    trader = _make_trader("CoreStrategy_paper")
    _install_venue(trader, [True, KeyboardInterrupt()])
    mock_monitor.reset_mock()

    with (
        patch.object(trader.config_sync, "poll", return_value=None),
        patch.object(trader, "process_strategy"),
        patch("quant.live.trader.time"),
    ):
        trader.run()

    heartbeats = emitted_events(mock_monitor, kind="heartbeat")
    assert len(heartbeats) == 1
    # Heartbeat carries the main-loop cycle drift series.
    assert isinstance(heartbeats[0].get("main_loop_lag_ns"), int)

    # Worker wrapper publishes dispatch jitter to the monitor plane.
    from quant.core._utils import tick_dispatch_ns

    captured: dict[str, int] = {}
    trader_inst = _make_trader("CoreStrategy_paper")
    trader_inst._monitor_emit = mock_monitor

    def _fake_process_strategy(strategy, now):
        captured["dispatch"] = tick_dispatch_ns()
        return []

    trader_inst.process_strategy = _fake_process_strategy
    submit_ns = time.perf_counter_ns() - 7_000_000  # pretend 7 ms of queue wait
    from quant.live.protocols import LiveStrategyProtocol

    trader_inst._process_strategy_timed(
        cast("LiveStrategyProtocol", object()),
        datetime.datetime.now(datetime.UTC),
        submit_ns,
    )
    assert captured["dispatch"] >= 7_000_000 - 1_000_000
    assert tick_dispatch_ns() == 0, "wrapper must restore the contextvar"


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
