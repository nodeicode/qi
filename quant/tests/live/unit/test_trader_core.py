"""
Tests for python/trader.py — the thin multi-threaded UnifiedTrader supervisor.

Asserts the engine-era surface is gone (no per-strategy TradingEngine objects,
no shared per-minute heartbeat) and that the supervisor manages one self-driving
``StrategyBase.run`` loop per strategy across a thread pool: loops are added /
removed / restarted on config updates without touching peers, each strategy gets
its own queue + closed-bar cursor (no shared mutable cursor across threads), and
the monitor heartbeat is a strategy-set cadence-lag / store-bounds series.
"""

from __future__ import annotations

import asyncio
import datetime
import logging
import os
import unittest
from dataclasses import dataclass
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock, patch

from quant.data import Feed
from quant.instruments import EquityInstrument
from quant.live.trader import UnifiedTrader
from quant.strategies.base import Strategy
from quant.utils.strategy_config import BaseStrategyConfig

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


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


class _LoopStrat(Strategy):
    """A minimal StrategyBase double with its own queue/cursor (built by the
    base at construction) — used to prove the supervisor keeps one cursor per
    strategy and never shares it across threads."""

    _SPY = EquityInstrument(symbol="SPY", venue="alpaca")
    instruments: ClassVar[list] = [_SPY]
    feeds: ClassVar[list] = [Feed(symbol="SPY", venue="alpaca", cadence="1m")]

    def __init__(self, name: str, venue: str = "alpaca") -> None:
        self.name = name
        self.venue = venue
        self.config = _Cfg()
        self.env = "paper"
        self.client_name = "paper"
        super().__init__()

    def fetch(self, now, venue) -> None:
        return None

    def decide(self, data, portfolio) -> list:
        return []


class _StubVenue:
    id = "alpaca"

    def __init__(self) -> None:
        self.execution_client = MagicMock()
        self.data_source = MagicMock()


def _make_trader(strategies=None, *, venue: _StubVenue | None = None) -> UnifiedTrader:
    """A UnifiedTrader with deps mocked and a stub venue pre-seeded so venue
    rebuilds (config updates) reuse it instead of constructing AlpacaVenue."""
    strategies = list(strategies or [])
    with (
        patch("quant.live.trader.AlpacaDataHandler", return_value=MagicMock()),
        patch("quant.live.trader.load_strategies", return_value=strategies),
    ):
        trader = UnifiedTrader()
    stub = venue if venue is not None else _StubVenue()
    trader.venues.setdefault("alpaca", stub)
    for s in trader.strategies:
        trader.venue_for[s.name] = stub
        trader._strategies_by_venue.setdefault("alpaca", []).append(s)
    return trader


def _strategy(name: str, venue: str = "alpaca") -> _LoopStrat:
    return _LoopStrat(name, venue)


def _mk(name: str) -> _LoopStrat:
    return _strategy(name)


# ===========================================================================
# Engine/heartbeat surface is gone
# ===========================================================================


def test_trader_holds_no_engines() -> None:
    trader = _make_trader([_mk("CoreStrategy_paper")])
    assert not hasattr(trader, "engines"), "per-strategy engine dict must be gone"
    assert not hasattr(trader, "_main_loop"), "shared per-minute heartbeat loop gone"
    assert not hasattr(trader, "_dispatch_strategies")
    assert not hasattr(trader, "_warm_up_all")


def test_trader_has_no_process_strategy_glue() -> None:
    trader = _make_trader([_mk("CoreStrategy_paper")])
    assert not hasattr(trader, "process_strategy")
    assert not hasattr(trader, "_process_strategy_timed")


class TestCleanupFunction(unittest.TestCase):
    def test_cleanup_calls_logging_shutdown(self) -> None:
        import quant.live.trader as trader_module

        with patch("logging.shutdown") as mock_shutdown:
            trader_module.cleanup()

        mock_shutdown.assert_called_once()


# ===========================================================================
# Loop lifecycle — add/remove/restart without touching peers
# ===========================================================================


def test_boot_registers_one_loop_per_strategy() -> None:
    trader = _make_trader([_mk("a_paper"), _mk("b_paper"), _mk("c_paper")])
    assert trader._loop_running("a_paper")
    assert trader._loop_running("b_paper")
    assert trader._loop_running("c_paper")


def test_apply_update_adds_loop_without_restarting_others() -> None:
    trader = _make_trader([_mk("keep_paper"), _mk("drop_paper")])
    keep_version = trader._strategy_versions["keep_paper"]

    new_instance = _mk("add_paper")
    with patch(
        "quant.live.trader.load_strategies",
        return_value=[_mk("keep_paper"), new_instance],
    ):
        trader._apply_config_update(
            {
                "strategies": [
                    {"name": "keep", "config": {}},
                    {"name": "add", "config": {}},
                ]
            }
        )

    assert trader._loop_running("add_paper")  # new loop started
    assert "keep_paper" in {s.name for s in trader.strategies}
    assert "drop_paper" not in {s.name for s in trader.strategies}
    # The kept loop was NOT restarted by the add/remove.
    assert trader._strategy_versions.get("keep_paper") == keep_version
    assert trader._loop_running("keep_paper")


def test_apply_update_removes_loop_without_restarting_others() -> None:
    trader = _make_trader([_mk("live_paper"), _mk("drop_paper")])
    live_version = trader._strategy_versions["live_paper"]

    with patch("quant.live.trader.load_strategies", return_value=[]):
        trader._apply_config_update({"strategies": [{"name": "live", "config": {}}]})

    assert not trader._loop_running("drop_paper")
    assert trader._loop_running("live_paper")
    assert trader._strategy_versions["live_paper"] == live_version


def test_apply_update_override_restarts_only_changed_strategy() -> None:
    """A kept strategy whose config changed is re-warmed (backfill invalidation)
    via a loop restart; an unchanged peer keeps its loop version."""
    trader = _make_trader([_mk("change_paper"), _mk("stable_paper")])
    before_change = trader._strategy_versions["change_paper"]
    stable_version = trader._strategy_versions["stable_paper"]

    with patch(
        "quant.live.trader.load_strategies",
        return_value=[_mk("change_paper"), _mk("stable_paper")],
    ):
        trader._apply_config_update(
            {
                "strategies": [
                    {"name": "change", "config": {"STOP_LOSS_PERCENT": 0.10}},
                    {"name": "stable", "config": {}},
                ]
            }
        )

    # Changed strategy's backfilled spans are invalidated (version bumped).
    assert trader._strategy_versions["change_paper"] > before_change
    assert trader._loop_running("change_paper")
    # Unchanged peer untouched.
    assert trader._strategy_versions["stable_paper"] == stable_version


def test_removed_strategy_leaves_no_venue_bookkeeping() -> None:
    trader = _make_trader([_mk("foo_paper")])
    with patch("quant.live.trader.load_strategies", return_value=[]):
        trader._apply_config_update({"strategies": []})
    assert trader.strategies == []
    assert not trader._loop_running("foo_paper")
    assert "foo_paper" not in trader._strategy_versions


# ===========================================================================
# Concurrency — per-strategy cursor/queue isolation (no shared mutable state)
# ===========================================================================


def test_n_strategies_share_a_venue_but_never_a_cursor() -> None:
    """N strategies on one venue each own a distinct pub/sub queue and closed-bar
    cursor (``_delivered_open``); the supervisor shares only the venue."""
    stubs = [_mk(f"loop{i}_paper") for i in range(3)]
    trader = _make_trader(stubs)
    for s in stubs:
        assert trader.venue_for[s.name].id == "alpaca"

    cursors = [id(s._delivered_open) for s in stubs]
    queues = [id(s._queue) for s in stubs]
    assert len(set(cursors)) == len(stubs), "each strategy owns a distinct cursor"
    assert len(set(queues)) == len(stubs), "each strategy owns a distinct queue"


def test_threads_run_n_strategies_on_one_venue_independently() -> None:
    """N strategies share one venue yet run concurrently as independent
    synchronous units: each ``decide``s from its own published frame, with no
    shared cursor or mutable stream across the threads."""
    import concurrent.futures
    from datetime import timezone as _tz

    import pandas as pd

    from quant.order import make_order
    from quant.portfolio import Portfolio, Side

    class _PubVenue:
        id = "alpaca"

        def __init__(self) -> None:
            self.execution_client = MagicMock()
            self.data_source = MagicMock()

        def is_open_at(self, now) -> bool:
            return True

        def allows_entry_at(self, now) -> bool:
            return True

        def reconstruct_portfolio(self, *, now):
            return Portfolio(starting_equity=100_000)

    class _PubStrat(_LoopStrat):
        def fetch(self, now, venue) -> None:
            boundary = self.next_closed(self.feeds[0], now)
            if boundary is None:
                return
            start = boundary - datetime.timedelta(days=3)
            bars = venue.data_source.get_data(self.feeds[0], start, boundary)
            self.publish(self.feeds[0], bars, now=now)
            self.advance_closed(self.feeds[0], boundary)

        def decide(self, data, portfolio) -> list:
            bars = data if hasattr(data, "empty") else None
            if bars is None or bars.empty:
                return []
            close = getattr(bars, "Close", None)
            if close is None or len(close) == 0:
                return []
            # BUY a single share against a freshly served close series.
            return [make_order(self.instruments[0], Side.BUY, 1, strategy=self.name)]

    venue = _PubVenue()
    now = datetime.datetime(2024, 1, 2, 9, 30, tzinfo=datetime.UTC)
    venue.data_source.get_data.return_value = pd.DataFrame(
        {"Close": [100.0, 100.5]},
        index=pd.to_datetime(["2024-01-02 09:30", "2024-01-02 09:31"]),
    )
    stubs = [_PubStrat(f"t{i}_paper") for i in range(4)]
    for s in stubs:
        venue.execution_client.submit.return_value = None

    def drive(s) -> int:
        records = asyncio.run(s.run(venue, [now]))
        # A submitted frame is recorded even when the author body returns no
        # orders, so count the actual BUY decisions, not just the record rows.
        return sum(len(r["decisions"]) for r in records)

    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as ex:
        counts = list(ex.map(drive, stubs))

    # Each strategy's loop made one BUY decision off its own close series.
    assert all(c >= 1 for c in counts), f"all loops must decide BUY: {counts}"


def test_start_registers_each_loop_independently() -> None:
    stubs = [_mk(f"s{i}_paper") for i in range(3)]
    trader = _make_trader(stubs)
    assert len([n for n in trader._stop_flags if trader._loop_running(n)]) == 3
    # Distinct stop Events allow stopping one loop without touching others.
    events = [trader._stop_flags[s.name] for s in stubs]
    assert len({id(e) for e in events}) == 3


# ===========================================================================
# Monitor wiring — strategy-set cadence-lag / store-bounds series
# ===========================================================================


def test_trader_monitor_heartbeat_is_strategy_set(mock_monitor) -> None:
    """Heartbeat is per-strategy cadence-lag/store-bounds, never a shared
    per-minute wall-clock pace."""
    from tests.live.conftest import emitted_events

    trader = _make_trader([_mk("CoreStrategy_paper")])
    mock_monitor.reset_mock()
    now = datetime.datetime(2024, 1, 2, 9, 30, tzinfo=datetime.UTC)

    trader._monitor_heartbeat(trader.strategies[0], now)

    beats = emitted_events(mock_monitor, kind="heartbeat")
    assert len(beats) == 1
    beat = beats[0]
    assert beat["strategy"] == "CoreStrategy_paper"
    assert isinstance(beat["cadence_lag_ns"], int)
    assert isinstance(beat["store_bounds_ns"], int)
    assert "main_loop_lag_ns" not in beat, "shared per-minute lag series is gone"


def test_live_stamps_emits_one_heartbeat_per_cycle_for_current_strategy(
    mock_monitor,
) -> None:
    """Each live-loop cycle emits exactly one heartbeat — for the cycle's own
    strategy only, never one per loaded strategy (the old N-fold inflation)."""
    import threading

    from tests.live.conftest import emitted_events

    strategies = [_mk("one_paper"), _mk("two_paper")]
    trader = _make_trader(strategies)
    trader._loop_cycle_seconds = 0.0
    mock_monitor.reset_mock()
    stop = threading.Event()

    async def _first_two_cycles() -> None:
        stamps = trader._live_stamps(strategies[0], SimpleNamespace(), stop)
        try:
            await stamps.__anext__()  # cycle 1 stamp
            await stamps.__anext__()  # cycle 1 heartbeat + cycle 2 stamp
        finally:
            await stamps.aclose()

    asyncio.run(_first_two_cycles())

    beats = emitted_events(mock_monitor, kind="heartbeat")
    assert len(beats) == 1, "one heartbeat per cycle, never N per strategy"
    assert beats[0]["strategy"] == "one_paper"


# ===========================================================================
# Monitor emit-hook wiring — run spans emit in live
# ===========================================================================


def test_boot_stamps_trader_emit_hook_onto_loaded_strategies(mock_monitor) -> None:
    """Each strategy loaded at boot carries the trader's emit hook so its run
    spans (FETCH/DECIDE/DECISION_SUBMIT/WARMUP_TOTAL) emit in live."""
    strategies = [_mk("CoreStrategy_paper"), _mk("B_paper")]
    trader = _make_trader(strategies)
    for s in strategies:
        assert s._monitor_emit is trader._monitor_emit


def test_start_loop_stamps_trader_emit_hook(mock_monitor) -> None:
    """A strategy entering the supervisor via ``_start_loop`` carries the
    trader's emit hook even when no venue binding is resolved yet."""
    trader = _make_trader([])
    strategy = _mk("CoreStrategy_paper")
    strategy._monitor_emit = None
    trader._start_loop(strategy)  # no venue bound: bookkeeps loop intent only
    assert strategy._monitor_emit is trader._monitor_emit


def test_config_update_reload_stamps_trader_emit_hook(mock_monitor) -> None:
    """Strategies in the basket after a config-update reload (added or kept)
    all carry the trader's emit hook."""
    trader = _make_trader([_mk("keep_paper")])
    added = _mk("add_paper")
    with patch(
        "quant.live.trader.load_strategies",
        return_value=[_mk("keep_paper"), added],
    ):
        trader._apply_config_update(
            {
                "strategies": [
                    {"name": "keep", "config": {}},
                    {"name": "add", "config": {}},
                ]
            }
        )
    assert added._monitor_emit is trader._monitor_emit
    for s in trader.strategies:
        assert s._monitor_emit is trader._monitor_emit


def test_run_emits_fetch_and_decide_spans_via_stamped_hook(mock_monitor) -> None:
    """With the hook stamped, a driven run emits FETCH + DECIDE (+ DECISION_
    SUBMIT) spans into the monitor; a cleared (None) hook emits nothing on an
    identical run."""
    from quant.order import make_order
    from quant.portfolio import Side
    from tests.live.conftest import emitted_events

    class _EmittingStrat(_LoopStrat):
        def fetch(self, now, venue) -> None:
            boundary = self.next_closed(self.feeds[0], now)
            if boundary is None:
                return
            start = boundary - datetime.timedelta(days=3)
            bars = venue.data_source.get_data(self.feeds[0], start, boundary)
            self.publish(self.feeds[0], bars, now=now)
            self.advance_closed(self.feeds[0], boundary)

        def decide(self, data, portfolio) -> list:
            return [make_order(self.instruments[0], Side.BUY, 1, strategy=self.name)]

    strategy = _EmittingStrat("CoreStrategy_paper")
    trader = _make_trader([strategy])
    assert strategy._monitor_emit is trader._monitor_emit

    venue = _StubVenue()
    venue.data_source.get_data.return_value = SimpleNamespace(
        empty=False, columns=["Close"]
    )
    venue.execution_client.submit.return_value = None

    mock_monitor.reset_mock()
    now = datetime.datetime(2024, 1, 2, 9, 30, tzinfo=datetime.UTC)
    records = asyncio.run(strategy.run(venue, [now]))
    assert records, "the dispatched frame must produce a decision record"

    kinds = {e.get("kind") for e in emitted_events(mock_monitor)}
    assert "fetch" in kinds, "FETCH span must emit into the monitor"
    assert "decide" in kinds, "DECIDE span must emit into the monitor"
    assert "submit" in kinds, "DECISION_SUBMIT span must emit into the monitor"

    # A cleared hook (telemetry disabled) emits nothing for the same run — the
    # cursor is reset so the frame publishes and decides identically.
    strategy._monitor_emit = None
    strategy._delivered_open = {}
    mock_monitor.reset_mock()
    asyncio.run(strategy.run(venue, [now]))
    assert mock_monitor.call_count == 0, "a None hook must emit nothing"


# ===========================================================================
# Config boot — a failed first poll is loud, never a silent zero-book
# ===========================================================================


def test_first_poll_failure_logs_prominent_boot_error(tmp_path, caplog) -> None:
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
    assert "file" in messages
    assert "payload" in messages


if __name__ == "__main__":
    unittest.main()
