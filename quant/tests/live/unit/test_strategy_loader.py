"""
Tests for python/strategy_loader.py

No network calls — quant.strategies.get_strategy and AlpacaDataHandler
are fully mocked.

Covers:
  - Empty strategies list → empty result
  - Entry missing 'name' field → warns and skips
  - Invalid 'clients' value (non-list, empty list, dict, string) → warns and skips
  - Unknown strategy class (get_strategy raises) → logs error and skips
  - Client not registered in data_handler.clients → warns and skips
  - Valid paper client → env='paper', name='<strat>_paper', client_name='paper'
  - Valid prod client → env='prod', name='<strat>_prod'
  - Non-prod non-paper client → env='paper' (fallback)
  - Config overrides applied to strategy.config
  - Multiple clients in one entry → multiple independent instances
  - Multiple strategy entries → aggregated into single list
  - Strategy __init__ raises → logs error and skips
"""

from __future__ import annotations

# Alpaca is stubbed per-test by the autouse fixture in quant/tests/live/conftest.py.
# ---------------------------------------------------------------------------
# Imports under test
# ---------------------------------------------------------------------------
import logging
import sys
from dataclasses import dataclass
from typing import Any, cast
from unittest.mock import MagicMock, patch

import pytest

from quant.live.strategy_loader import load_strategies

_logger = logging.getLogger("test_strategy_loader")


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------


class _FakeConfig:
    INTERVAL = "1h"
    SOME_PARAM = 42
    OTHER_PARAM = "default"


class _FakeStrategy:
    def __init__(self) -> None:
        self.name: str = "FakeStrategy"
        self.env: str = ""
        self.client_name: str = ""
        self.config = _FakeConfig()


def _make_clients(client_names: list[str] | None = None) -> dict:
    """A venue-owned broker client ledger (load_strategies takes this, not a
    data handler — the trader resolves the ledger from the venue's auth)."""
    names = client_names or ["paper"]
    return {n: MagicMock() for n in names}


# ===========================================================================
# load_strategies
# ===========================================================================


class TestLoadStrategies:
    _PATCH = "quant.live.strategy_loader.get_strategy"

    def test_empty_strategies_returns_empty_list(self) -> None:
        result = load_strategies({"strategies": []}, _make_clients(), _logger)

        assert result == []

    def test_no_strategies_key_returns_empty_list(self) -> None:
        result = load_strategies({}, _make_clients(), _logger)

        assert result == []

    def test_missing_name_skips_entry(self) -> None:
        config = {"strategies": [{"clients": ["paper"]}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(), _logger)

        assert result == []

    @pytest.mark.parametrize("clients_val", [{}, "paper", []])
    def test_invalid_clients_skips_entry(self, clients_val: object) -> None:
        config = {"strategies": [{"name": "FakeStrategy", "clients": clients_val}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(), _logger)

        assert result == []

    def test_unknown_strategy_class_skips(self) -> None:
        config = {"strategies": [{"name": "NoSuchStrategy", "clients": ["paper"]}]}

        with patch(self._PATCH) as mock_get:
            mock_get.side_effect = KeyError("NoSuchStrategy")
            result = load_strategies(config, _make_clients(), _logger)

        assert result == []

    def test_client_not_in_data_handler_skips(self) -> None:
        config = {"strategies": [{"name": "FakeStrategy", "clients": ["prod"]}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(["paper"]), _logger)

        assert result == []

    def test_valid_paper_client_sets_correct_attrs(self) -> None:
        config = {"strategies": [{"name": "FakeStrategy", "clients": ["paper"]}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(["paper"]), _logger)

        assert len(result) == 1
        s = result[0]
        assert s.env == "paper"
        assert s.name == "FakeStrategy_paper"
        assert s.client_name == "paper"

    def test_valid_prod_client_sets_env_prod(self) -> None:
        config = {"strategies": [{"name": "FakeStrategy", "clients": ["prod"]}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(["prod"]), _logger)

        assert len(result) == 1
        assert result[0].env == "prod"
        assert result[0].name == "FakeStrategy_prod"

    def test_non_prod_non_paper_client_env_is_paper(self) -> None:
        config = {"strategies": [{"name": "FakeStrategy", "clients": ["paper2"]}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(["paper2"]), _logger)

        assert result[0].env == "paper"

    def test_config_overrides_applied_to_strategy(self) -> None:
        config = {
            "strategies": [
                {
                    "name": "FakeStrategy",
                    "clients": ["paper"],
                    "config": {"SOME_PARAM": 99, "OTHER_PARAM": "overridden"},
                }
            ]
        }

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(["paper"]), _logger)

        assert result[0].config.SOME_PARAM == 99
        assert result[0].config.OTHER_PARAM == "overridden"

    def test_config_overrides_do_not_affect_other_instances(self) -> None:
        """Each client gets its own instance, so overrides are independent."""
        config = {
            "strategies": [
                {
                    "name": "FakeStrategy",
                    "clients": ["paper", "prod"],
                    "config": {"SOME_PARAM": 77},
                }
            ]
        }

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(["paper", "prod"]), _logger)

        assert len(result) == 2
        assert all(s.config.SOME_PARAM == 77 for s in result)

    def test_multiple_clients_produce_multiple_instances(self) -> None:
        config = {
            "strategies": [{"name": "FakeStrategy", "clients": ["paper", "prod"]}]
        }

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(["paper", "prod"]), _logger)

        assert len(result) == 2
        names = {s.name for s in result}
        assert names == {"FakeStrategy_paper", "FakeStrategy_prod"}

    def test_multiple_strategy_entries_aggregated(self) -> None:
        config = {
            "strategies": [
                {"name": "FakeStrategy", "clients": ["paper"]},
                {"name": "FakeStrategy", "clients": ["prod"]},
            ]
        }

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(["paper", "prod"]), _logger)

        assert len(result) == 2

    def test_legacy_three_method_strategy_is_rejected_with_no_shim(self) -> None:
        # spec `strategy-sdk`: a legacy 3-method strategy (no ``decide``) is
        # clearly rejected at load time, not silently migrated.
        class LegacyThreeMethod:
            def __init__(self) -> None:
                self.name = "legacy"
                self.env = ""
                self.client_name = ""
                self.config = _FakeConfig()

            def calculate_indicators(self, df, **kw):
                return df

            def generate_signals(self, df):
                return df

            def manage_trade(self, position, df):
                return 0

        config = {"strategies": [{"name": "Legacy", "clients": ["paper"]}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = LegacyThreeMethod
            result = load_strategies(config, _make_clients(["paper"]), _logger)

        assert result == []  # rejected, no strategy produced

    def test_declarative_strategy_venue_assigned_from_config(self) -> None:
        # spec `strategy-sdk` loader: a declarative strategy has its venue
        # assigned from ``config.venue`` (surviving any config override).
        class Declarative:
            def __init__(self) -> None:
                self.name = "Declarative"
                self.env = ""
                self.client_name = ""
                self.config = _FakeConfig()
                self.config.venue = "backtest"

            def decide(self, events, portfolio):
                return []

        config = {"strategies": [{"name": "Declarative", "clients": ["paper"]}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = Declarative
            result = load_strategies(config, _make_clients(["paper"]), _logger)

        assert len(result) == 1
        assert result[0].venue == "backtest"

    def test_strategy_init_exception_skips_that_client(self) -> None:
        class ExplodingStrategy:
            def __init__(self) -> None:
                raise RuntimeError("init failed")

        config = {"strategies": [{"name": "FakeStrategy", "clients": ["paper"]}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = ExplodingStrategy
            result = load_strategies(config, _make_clients(["paper"]), _logger)

        assert result == []

    def test_partial_failure_keeps_succeeding_instances(self) -> None:
        """If one client fails init, the other should still be returned."""
        call_count = 0

        class SometimesExploding:
            def __init__(self) -> None:
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    raise RuntimeError("first init fails")
                self.name: str = "FakeStrategy"
                self.env: str = ""
                self.client_name: str = ""
                self.config = _FakeConfig()

        config = {
            "strategies": [{"name": "FakeStrategy", "clients": ["paper", "prod"]}]
        }

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = SometimesExploding
            result = load_strategies(config, _make_clients(["paper", "prod"]), _logger)

        # Second instance should succeed
        assert len(result) == 1

    def test_default_clients_is_paper_when_missing(self) -> None:
        """When 'clients' key is absent, defaults to ['paper']."""
        config = {"strategies": [{"name": "FakeStrategy"}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(["paper"]), _logger)

        assert len(result) == 1
        assert result[0].client_name == "paper"

    def test_no_config_overrides_uses_strategy_defaults(self) -> None:
        config = {"strategies": [{"name": "FakeStrategy", "clients": ["paper"]}]}

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(["paper"]), _logger)

        assert result[0].config.SOME_PARAM == 42  # unchanged default


# ===========================================================================
# P0.6 — empty books and blocked overrides fail loudly
# ===========================================================================


class _NoConfigStrategy:
    """A strategy whose config is None (never populated by the author)."""

    def __init__(self) -> None:
        self.name = "NoConfigStrategy"
        self.env = ""
        self.client_name = ""


@dataclass(frozen=True)
class _FrozenConfig:
    """An immutable config surface — overrides cannot be applied to it."""

    INTERVAL: str = "1h"
    SOME_PARAM: int = 42


class TestEmptyBookFailsLoudly:
    _PATCH = "quant.live.strategy_loader.get_strategy"

    def test_raise_on_empty_when_declared_but_nothing_loaded(self) -> None:
        """The unregistered 'paper' client leaves an empty book; with clients
        registered, the loader must raise instead of silently running nothing."""
        config = {"strategies": [{"name": "FakeStrategy", "clients": ["paper"]}]}
        dh = _make_clients(["prod"])  # 'paper' is NOT registered

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            with pytest.raises(RuntimeError, match="empty book"):
                load_strategies(config, dh, _logger, raise_on_empty=True)

    def test_raise_on_empty_skipped_for_pause_all_config(self) -> None:
        """A legitimately empty strategies list (pause-all) never raises."""
        assert (
            load_strategies(
                {"strategies": []}, _make_clients(), _logger, raise_on_empty=True
            )
            == []
        )
        assert load_strategies({}, _make_clients(), _logger, raise_on_empty=True) == []

    def test_default_keeps_silent_empty_for_update_path(self) -> None:
        """Update-path call sites pass no flag: a transient load failure returns
        an empty list without raising (a running strategy is never wiped)."""
        config = {"strategies": [{"name": "FakeStrategy", "clients": ["paper"]}]}
        dh = _make_clients(["prod"])

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            assert load_strategies(config, dh, _logger) == []

    def test_override_on_missing_config_skips_loudly(self, caplog) -> None:
        config = {
            "strategies": [
                {"name": "NoConfigStrategy", "clients": ["paper"], "config": {"X": 1}}
            ]
        }

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _NoConfigStrategy
            with caplog.at_level(logging.ERROR, logger="test_strategy_loader"):
                result = load_strategies(config, _make_clients(), _logger)

        assert result == []
        assert "no config object" in " | ".join(r.message for r in caplog.records)

    def test_override_on_readonly_config_skips_loudly(self, caplog) -> None:
        class _FrozenStrategy(_FakeStrategy):
            def __init__(self) -> None:
                super().__init__()
                self.config = _FrozenConfig()

        config = {
            "strategies": [
                {
                    "name": "FrozenStrategy",
                    "clients": ["paper"],
                    "config": {"SOME_PARAM": 7},
                }
            ]
        }

        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FrozenStrategy
            with caplog.at_level(logging.ERROR, logger="test_strategy_loader"):
                result = load_strategies(config, _make_clients(), _logger)

        assert result == []
        assert "read-only" in " | ".join(r.message for r in caplog.records)


# ===========================================================================
# Factory seam — a plugin constructs its own strategy
# ===========================================================================


class TestFactorySeam:
    _PATCH = "quant.live.strategy_loader.get_strategy"

    def test_factory_constructs_with_declared_config_and_client(self) -> None:
        """The factory receives the class, its declared config and the client."""
        declared_config = _FakeConfig()
        calls: list[tuple] = []

        class _PluginStrategy(_FakeStrategy):
            config = declared_config

            def __init__(self, quote_source: str) -> None:
                super().__init__()
                self.quote_source = quote_source

        def factory(StrategyClass, strat_config, client_name):
            calls.append((StrategyClass, strat_config, client_name))
            return StrategyClass(quote_source=f"quotes-{client_name}")

        config = {"strategies": [{"name": "PluginStrategy", "clients": ["paper"]}]}
        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _PluginStrategy
            result = load_strategies(config, _make_clients(), _logger, factory=factory)

        (strategy,) = result
        plugin = cast("Any", strategy)
        assert calls == [(_PluginStrategy, declared_config, "paper")]
        assert plugin.quote_source == "quotes-paper"
        # The loader still stamps the live identity on what the factory built.
        assert (plugin.name, plugin.env, plugin.client_name) == (
            "PluginStrategy_paper",
            "paper",
            "paper",
        )

    def test_default_factory_constructs_with_no_arguments(self) -> None:
        """Without a factory the loader keeps today's ``StrategyClass()``."""
        config = {"strategies": [{"name": "FakeStrategy", "clients": ["paper"]}]}
        with patch(self._PATCH) as mock_get:
            mock_get.return_value = _FakeStrategy
            result = load_strategies(config, _make_clients(), _logger)

        (strategy,) = result
        assert cast("Any", strategy).name == "FakeStrategy_paper"
