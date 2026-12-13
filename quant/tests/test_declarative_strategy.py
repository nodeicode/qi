"""Declarative strategy surface (spec `strategy-sdk` Strategy execution protocol).

Verifies the four construction-time protocol scenarios of ``StrategyBase``: a
strategy missing ``fetch`` or ``decide`` is rejected naming what is missing, a
valid strategy constructs with resolvable declarations, the declarative
surface resolves, and a legacy 3-method contract is clearly rejected.
"""

from __future__ import annotations

from typing import ClassVar

import pytest

from quant.core import StrategyBase
from quant.instruments import EquityInstrument
from quant.order import Order
from quant.strategies.example_equity.strategy import ExampleEquityConfig
from quant.venue.base import Venue

_SPY = EquityInstrument(symbol="SPY", venue="backtest")


def _config() -> ExampleEquityConfig:
    return ExampleEquityConfig(venue="backtest")


class _Valid(StrategyBase):
    """A valid strategy: both fetch and decide are implemented."""

    name: ClassVar[str] = "valid"
    venue: ClassVar[str] = "backtest"

    def __init__(self, config=None) -> None:
        super().__init__(config or _config())

    def fetch(self, now: object, venue: Venue) -> None:
        return None

    def decide(self, data: object, portfolio: object) -> list[Order]:
        return []


class _LegacyThreeMethod(StrategyBase):
    """The removed 3-method contract (no fetch / decide on the surface)."""

    name: ClassVar[str] = "legacy"

    def calculate_indicators(self):
        return None

    def generate_signals(self):
        return None

    def manage_trade(self):
        return None


def test_missing_method_rejected_at_construction() -> None:
    """A strategy missing fetch or decide is rejected naming what is missing."""

    class _OnlyFetch(StrategyBase):
        name = "only_fetch"
        venue = "backtest"

        def __init__(self):
            self.config = _config()
            StrategyBase.__init__(self)

        def fetch(self, now: object, venue: Venue) -> None:
            return None

    with pytest.raises(TypeError) as exc:
        _OnlyFetch()
    assert "decide" in str(exc.value)

    class _OnlyDecide(StrategyBase):
        name = "only_decide"
        venue = "backtest"

        def __init__(self):
            self.config = _config()
            StrategyBase.__init__(self)

        def decide(self, data: object, portfolio: object) -> list[Order]:
            return []

    with pytest.raises(TypeError) as exc:
        _OnlyDecide()
    assert "fetch" in str(exc.value)


def test_legacy_three_method_strategy_rejected() -> None:
    """The removed 3-method contract is clearly rejected: no fetch/decide
    surface exists, so construction names both missing methods (no silent
    migration, no partial behavior)."""
    with pytest.raises(TypeError) as exc:
        _LegacyThreeMethod(_config())
    assert "fetch" in str(exc.value)
    assert "decide" in str(exc.value)


def test_valid_strategy_accepted() -> None:
    strategy = _Valid()
    assert strategy.name == "valid"
    assert strategy.venue == "backtest"
    assert strategy.instruments == [_SPY]
    assert callable(strategy.fetch)
    assert callable(strategy.decide)


def test_declarative_surface_resolves() -> None:
    """The declarations resolve through the base: config is the source of
    truth, the feed/cadence declaration is present, and both methods callable."""
    strategy = _Valid()
    assert len(strategy.feeds) == 1
    assert strategy.feeds[0].symbol == "SPY"
    assert strategy.config.venue == "backtest"


def test_config_not_base_strategy_config_rejected() -> None:
    class _BadConfig(StrategyBase):
        fetch = _Valid.fetch
        decide = _Valid.decide

    # A deliberately wrong type reaches the constructor to prove the
    # BaseStrategyConfig validation fires (rejected loudly, never silently).
    with pytest.raises(TypeError) as exc:
        _BadConfig(config=object())  # type: ignore[arg-type]
    assert "BaseStrategyConfig" in str(exc.value)


def test_unknown_venue_rejected_at_construction() -> None:
    class _BadVenue(_Valid):
        name = "bad_venue"

        def __init__(self):
            self.config = ExampleEquityConfig(venue="not_a_registered_venue")
            StrategyBase.__init__(self)

    with pytest.raises(ValueError) as exc:
        _BadVenue()
    assert "not_a_registered_venue" in str(exc.value)
    assert "backtest" in str(exc.value)


def test_registered_venue_accepted_at_construction() -> None:
    for venue_id in ("backtest", "alpaca"):

        class V(_Valid):
            name = "v"

            def __init__(self):
                self.config = ExampleEquityConfig(venue=venue_id)
                StrategyBase.__init__(self)

        V()
