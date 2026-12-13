"""
Tests for UnifiedTrader._apply_config_update — live config reconciliation.

Covers the loop-supervisor lifecycle (the engine dict is gone):
  - Config-removed strategy's loop is stopped and its bookkeeping dropped
  - Config-added strategy's loop is registered without restarting peers
  - Override-changed strategy's loop is restarted (backfill invalidation)
    without restarting unchanged peers
  - Base-name extraction is exact (rsplit on "_")
  - Removal decision uses raw config, not load_strategies success
  - Empty / malformed config entries are ignored; a payload whose strategies
    list is non-empty but all malformed is rejected to avoid wiping the basket
"""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import MagicMock, patch

from quant.utils.strategy_config import BaseStrategyConfig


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


class _StubVenue:
    id = "alpaca"

    def __init__(self) -> None:
        self.execution_client = MagicMock()
        self.data_source = MagicMock()


def _make_strategy(full_name: str, *, client: str = "paper") -> MagicMock:
    s = MagicMock()
    s.name = full_name
    s.client_name = client
    s.env = "paper"
    s.config = _Cfg()
    s.venue = "alpaca"
    s.feeds = []
    return s


def _make_trader(initial_strategies):
    """Construct a UnifiedTrader with all external deps mocked and a stub venue
    pre-seeded so venue rebuilds reuse it."""
    with (
        patch("quant.live.trader.AlpacaDataHandler") as mock_dh_cls,
        patch("quant.live.trader.load_strategies", return_value=initial_strategies),
        patch("quant.live.trader.resolve_env", return_value="staging"),
    ):
        mock_dh = MagicMock()
        mock_dh.clients = {"paper": MagicMock()}
        mock_dh_cls.return_value = mock_dh

        from quant.live.trader import UnifiedTrader

        trader = UnifiedTrader()
    trader.venues.setdefault("alpaca", _StubVenue())
    for s in trader.strategies:
        trader.venue_for[s.name] = trader.venues["alpaca"]
        trader._strategies_by_venue.setdefault("alpaca", []).append(s)
    return trader


def _apply(trader, strategies, strategies_cfg):
    with patch("quant.live.trader.load_strategies", return_value=strategies):
        trader._apply_config_update({"strategies": strategies_cfg})


# ===========================================================================
# Removed strategies
# ===========================================================================


class TestRemoved:
    def test_strategy_removed_from_config_is_dropped(self) -> None:
        s = _make_strategy("foo_paper")
        trader = _make_trader([s])
        assert s.name in {x.name for x in trader.strategies}
        assert trader._loop_running("foo_paper")

        _apply(trader, [], [])

        assert trader.strategies == []
        assert not trader._loop_running("foo_paper")

    def test_removed_strategy_leaves_no_venue_bookkeeping(self) -> None:
        s = _make_strategy("foo_paper")
        trader = _make_trader([s])

        _apply(trader, [], [])

        assert trader.strategies == []
        assert not trader._loop_running("foo_paper")
        assert "foo_paper" not in trader.venue_for


class TestAdded:
    def test_added_strategy_loop_registered_into_all_state_dicts(self) -> None:
        existing = _make_strategy("foo_paper")
        trader = _make_trader([existing])

        new_instance = _make_strategy("bar_paper")

        _apply(trader, [existing, new_instance], [{"name": "foo"}, {"name": "bar"}])

        assert "bar_paper" in {s.name for s in trader.strategies}
        assert trader._loop_running("bar_paper")
        assert "bar_paper" in trader.venue_for

    def test_re_added_strategy_gets_fresh_loop_generation(self) -> None:
        """A strategy that is removed then re-added must receive a fresh loop
        generation, not the stale stop-flag/future from its previous run."""
        s = _make_strategy("foo_paper")
        trader = _make_trader([s])

        # Step 1 — remove.
        _apply(trader, [], [])
        assert not trader._loop_running("foo_paper")

        # Step 2 — re-add.
        new_instance = _make_strategy("foo_paper")
        _apply(trader, [new_instance], [{"name": "foo"}])

        assert trader._loop_running("foo_paper")
        assert "foo_paper" in trader._strategy_versions


class TestOverrides:
    def test_changed_strategy_loop_restarted_without_restarting_others(self) -> None:
        """An override change invalidates that strategy's backfilled spans (its
        loop is restarted, version bumped) while an unchanged peer keeps its
        loop generation (not restarted)."""
        s = _make_strategy("foo_paper")
        peer = _make_strategy("peer_paper")
        trader = _make_trader([s, peer])
        original_id = id(trader.strategies[0])
        foo_version_before = trader._strategy_versions["foo_paper"]
        peer_version_before = trader._strategy_versions["peer_paper"]

        _apply(
            trader,
            [_make_strategy("foo_paper"), _make_strategy("peer_paper")],
            [
                {"name": "foo", "config": {"STOP_LOSS_PERCENT": 0.20}},
                {"name": "peer", "config": {}},
            ],
        )

        # In-place mutation on the same instance.
        assert id(trader.strategies[0]) == original_id
        assert trader.strategies[0].config.STOP_LOSS_PERCENT == 0.20
        # Changed strategy's loop was restarted (backfill invalidated).
        assert trader._strategy_versions["foo_paper"] > foo_version_before
        assert trader._loop_running("foo_paper")
        # Unchanged peer's loop untouched.
        assert trader._strategy_versions["peer_paper"] == peer_version_before

    def test_unknown_override_key_skipped_with_warning(self, caplog) -> None:
        import logging

        s = _make_strategy("foo_paper")
        trader = _make_trader([s])

        with (
            caplog.at_level(logging.WARNING, logger="UnifiedTrader"),
            patch(
                "quant.live.trader.load_strategies",
                return_value=[_make_strategy("foo_paper")],
            ),
        ):
            trader._apply_config_update(
                {"strategies": [{"name": "foo", "config": {"DOES_NOT_EXIST": 1}}]}
            )

        assert "unknown key 'DOES_NOT_EXIST'" in caplog.text


# ===========================================================================
# Exact base-name extraction (rsplit on "_") — no prefix collisions
# ===========================================================================


class TestExactBaseMatch:
    def test_correct_base_wins_when_other_base_is_a_prefix(self) -> None:
        s = _make_strategy("ml_tech_range_paper")
        trader = _make_trader([s])
        s.config.STOP_LOSS_PERCENT = 0.01

        _apply(
            trader,
            [_make_strategy("ml_tech_range_paper")],
            [
                {"name": "ml_tech", "config": {"STOP_LOSS_PERCENT": 0.99}},
                {"name": "ml_tech_range", "config": {"STOP_LOSS_PERCENT": 0.42}},
            ],
        )

        assert trader.strategies[0].config.STOP_LOSS_PERCENT == 0.42

    def test_strategy_removed_when_only_a_prefix_base_remains(self) -> None:
        s = _make_strategy("ml_tech_range_paper")
        trader = _make_trader([s])

        _apply(trader, [], [{"name": "ml_tech", "config": {}}])

        assert "ml_tech_range_paper" not in {x.name for x in trader.strategies}
        assert not trader._loop_running("ml_tech_range_paper")


# ===========================================================================
# Robustness against load_strategies failures and malformed config
# ===========================================================================


class TestRobustness:
    def test_load_strategies_failure_does_not_remove_still_desired_strategy(
        self,
    ) -> None:
        s = _make_strategy("foo_paper")
        trader = _make_trader([s])

        _apply(trader, [], [{"name": "foo", "config": {}}])

        assert "foo_paper" in {x.name for x in trader.strategies}
        assert trader._loop_running("foo_paper")

    def test_malformed_config_entries_ignored(self) -> None:
        s = _make_strategy("foo_paper")
        trader = _make_trader([s])

        _apply(
            trader,
            [_make_strategy("foo_paper")],
            [
                {"clients": ["paper"]},  # missing name
                {"name": 42, "config": {}},  # non-string name
                {"name": "foo", "config": {}},  # valid — keeps foo_paper
            ],
        )

        assert "foo_paper" in {x.name for x in trader.strategies}

    def test_non_dict_entries_in_strategies_list_ignored(self) -> None:
        s = _make_strategy("foo_paper")
        trader = _make_trader([s])

        _apply(
            trader,
            [_make_strategy("foo_paper")],
            ["not_a_dict", 42, None, {"name": "foo", "config": {}}],
        )

        assert "foo_paper" in {x.name for x in trader.strategies}

    def test_setattr_exception_is_caught_and_logged(self, caplog) -> None:
        import logging

        class _StrictConfig:
            STOP_LOSS_PERCENT: float = 0.05
            TAKE_PROFIT_PERCENT: float = 0.10

            def __setattr__(self, name: str, value: object) -> None:
                if name == "STOP_LOSS_PERCENT":
                    raise ValueError("read-only")
                object.__setattr__(self, name, value)

        s = _make_strategy("foo_paper")
        trader = _make_trader([s])
        trader.strategies[0].config = _StrictConfig()

        with (
            caplog.at_level(logging.ERROR, logger="UnifiedTrader"),
            patch(
                "quant.live.trader.load_strategies",
                return_value=[_make_strategy("foo_paper")],
            ),
        ):
            trader._apply_config_update(
                {
                    "strategies": [
                        {
                            "name": "foo",
                            "config": {
                                "STOP_LOSS_PERCENT": 0.99,  # will raise
                                "TAKE_PROFIT_PERCENT": 0.55,  # must still apply
                            },
                        }
                    ]
                }
            )

        assert "failed to set 'STOP_LOSS_PERCENT'" in caplog.text
        assert trader.strategies[0].config.TAKE_PROFIT_PERCENT == 0.55

    def test_simultaneous_add_and_remove_in_one_update(self) -> None:
        old_s = _make_strategy("old_paper")
        trader = _make_trader([old_s])

        new_s = _make_strategy("new_paper")
        _apply(trader, [new_s], [{"name": "new", "config": {}}])

        names = {s.name for s in trader.strategies}
        assert "old_paper" not in names
        assert "new_paper" in names
        assert not trader._loop_running("old_paper")
        assert trader._loop_running("new_paper")
        assert "new_paper" in trader.venue_for
        assert "old_paper" not in trader.venue_for

    def test_client_change_removes_old_instance_and_adds_new(self) -> None:
        old_s = _make_strategy("quant_range_1d_paper2", client="paper2")
        trader = _make_trader([old_s])

        new_s = _make_strategy("quant_range_1d_paper", client="paper")
        _apply(trader, [new_s], [{"name": "quant_range_1d", "config": {}}])

        names = {s.name for s in trader.strategies}
        assert "quant_range_1d_paper2" not in names
        assert "quant_range_1d_paper" in names
        assert not trader._loop_running("quant_range_1d_paper2")
        assert trader._loop_running("quant_range_1d_paper")

    def test_executor_not_a_persistent_attribute(self) -> None:
        s = _make_strategy("foo_paper")
        trader = _make_trader([s])
        assert not hasattr(trader, "executor")
        assert not hasattr(trader, "engines")

    def test_all_malformed_payload_rejected_to_avoid_wiping_strategies(
        self, caplog
    ) -> None:
        import logging

        s = _make_strategy("foo_paper")
        trader = _make_trader([s])

        with (
            caplog.at_level(logging.ERROR, logger="UnifiedTrader"),
            patch("quant.live.trader.load_strategies", return_value=[]),
        ):
            trader._apply_config_update(
                {
                    "strategies": [
                        {"clients": ["paper"]},  # missing name
                        {"name": 42},  # non-string name
                        "not_a_dict",
                    ]
                }
            )

        assert "foo_paper" in {x.name for x in trader.strategies}
        assert trader._loop_running("foo_paper")
        assert "no valid strategy entries" in caplog.text

    def test_null_config_override_treated_as_empty(self) -> None:
        s = _make_strategy("foo_paper")
        trader = _make_trader([s])
        original_stop_loss = s.config.STOP_LOSS_PERCENT

        _apply(trader, [_make_strategy("foo_paper")], [{"name": "foo", "config": None}])

        assert original_stop_loss == trader.strategies[0].config.STOP_LOSS_PERCENT


# ===========================================================================
# Line 249 — continue when strategy has no 'config' attribute
# ===========================================================================


class TestKeptStrategyWithoutConfig:
    def test_no_config_attr_skips_override_silently(self) -> None:
        s = _make_strategy("foo_paper")
        trader = _make_trader([s])

        # Replace with a strategy object that intentionally has no 'config'.
        s_no_config = MagicMock(spec=["name", "client_name", "env"])
        s_no_config.name = "foo_paper"
        s_no_config.client_name = "paper"
        s_no_config.env = "paper"
        trader.strategies = [s_no_config]

        with patch("quant.live.trader.load_strategies", return_value=[s_no_config]):
            trader._apply_config_update(
                {"strategies": [{"name": "foo", "config": {"SOME_KEY": 1}}]}
            )

        # No error — the no-config continue path was hit; no config attribute.
        assert not hasattr(s_no_config, "config")
