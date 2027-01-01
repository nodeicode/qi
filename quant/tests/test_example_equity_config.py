"""Validation on ``ExampleEquityConfig`` — the reference strategy's own config.

A strategy owns its config, so the checks here are the example's: each value it
declares has a domain that keeps a run from breaking quietly, an invalid value
is rejected at construction naming the offending field, and the "feature
disabled" sentinels real configs use stay legal.
"""

from __future__ import annotations

import pytest

from quant.instruments import EquityInstrument
from quant.strategies.example_equity.config import ExampleEquityConfig

_SPY = EquityInstrument(symbol="SPY", venue="backtest")


def _kwargs(**overrides) -> dict:
    base = {
        "PRE_LOAD_DAYS": 100,
        "INITIAL_CAPITAL": 25_000.0,
        "MAX_CONCURRENT_POSITIONS": 1,
        "STOP_LOSS_PERCENT": 0.3,
        "TAKE_PROFIT_PERCENT": 2.0,
        "USE_TRAIL_LOSS": False,
        "MAX_HOLDING_MINUTES": 360,
        "MIN_SIGNAL_CONFIDENCE": 0.5,
        "BASE_SLIPPAGE_FACTOR": 0.002,
        "instruments": [_SPY],
        "venue": "backtest",
    }
    base.update(overrides)
    return base


def test_valid_config_constructs() -> None:
    cfg = ExampleEquityConfig(**_kwargs())
    assert cfg.instruments == [_SPY]
    assert cfg.venue == "backtest"


def test_engine_knobs_are_not_config_fields() -> None:
    """Cadence, sizing and ticker knobs belong to the strategy body, not the
    config: passing one is a contract mistake."""
    cfg = ExampleEquityConfig(**_kwargs())
    for knob in (
        "INTERVAL",
        "MANAGE_INTERVAL",
        "CAPITAL_PER_TRADE",
        "TICKERS",
        "MIN_OPTION_DTE",
        "MIN_SPREAD_WIDTH",
        "OPTION_STRIKE_METHOD",
    ):
        assert not hasattr(cfg, knob), f"{knob} should not be a config field"

    with pytest.raises(TypeError):
        ExampleEquityConfig(**_kwargs(INTERVAL="1h"))


def test_sentinel_disable_values_are_allowed() -> None:
    # Real configs use -1 / 999 as "feature disabled" sentinels — these must
    # NOT be rejected by validation.
    cfg = ExampleEquityConfig(
        **_kwargs(
            STOP_LOSS_PERCENT=999,
            TAKE_PROFIT_PERCENT=-1.0,
        )
    )
    assert cfg.TAKE_PROFIT_PERCENT == -1.0


def test_canonical_reference_config_resolves() -> None:
    """The shipped example config is the shape a host reads its knobs from."""
    cfg = ExampleEquityConfig(
        instruments=[_SPY],
        venue="backtest",
        INITIAL_CAPITAL=100_000.0,
        PRE_LOAD_DAYS=60,
        STOP_LOSS_PERCENT=0.05,
        TAKE_PROFIT_PERCENT=-1.0,
        MAX_HOLDING_MINUTES=60 * 24 * 30,
        BASE_SLIPPAGE_FACTOR=0.001,
    )
    assert cfg.venue == "backtest"
    assert cfg.instruments  # the declarations the run routes on
    assert cfg.INITIAL_CAPITAL == 100_000.0


@pytest.mark.parametrize(
    "overrides",
    [
        {"PRE_LOAD_DAYS": -1},
        {"INITIAL_CAPITAL": 0},
        {"INITIAL_CAPITAL": -100},
        {"MAX_CONCURRENT_POSITIONS": 0},
        {"MAX_HOLDING_MINUTES": 0},
        {"BASE_SLIPPAGE_FACTOR": -0.01},
        {"DATA_DELAY": -1},
        {"BARS_LOOKBACK_DAYS": 0},
        {"instruments": "not-a-list"},
        {"venue": 123},
    ],
)
def test_invalid_config_raises_value_error(overrides):
    with pytest.raises(ValueError):
        ExampleEquityConfig(**_kwargs(**overrides))


def test_error_message_lists_all_violations() -> None:
    with pytest.raises(ValueError) as exc_info:
        ExampleEquityConfig(
            **_kwargs(
                MAX_CONCURRENT_POSITIONS=0,
                instruments="bad",
                venue=123,  # not a str — structural type violation
            )
        )
    message = str(exc_info.value)
    assert "MAX_CONCURRENT_POSITIONS" in message
    assert "instruments" in message
    assert "venue" in message
