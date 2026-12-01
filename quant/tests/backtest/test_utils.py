"""Unit tests for standalone backtest utility functions."""

from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from quant.backtest.utils import calculate_metrics
from quant.utils.fills import apply_slippage


def _slippage_config(*, per_share: float = 0.0, factor: float = 0.0):
    """Minimal config shape consumed by ``apply_slippage``."""
    return SimpleNamespace(
        SLIPPAGE_PER_SHARE=per_share,
        BASE_SLIPPAGE_FACTOR=factor,
    )


class TestApplySlippage:
    def test_no_slippage_returns_raw_price(self):
        assert apply_slippage(_slippage_config(), 100.0, 1, is_entry=True) == 100.0

    @pytest.mark.parametrize(
        ("direction", "is_entry", "expected"),
        [
            (1, True, 100.01),
            (-1, True, 99.99),
            (1, False, 99.99),
            (-1, False, 100.01),
        ],
    )
    def test_per_share_slippage_uses_order_side(self, direction, is_entry, expected):
        result = apply_slippage(
            _slippage_config(per_share=0.01), 100.0, direction, is_entry
        )
        assert result == pytest.approx(expected)

    def test_factor_slippage_applies_when_per_share_is_disabled(self):
        result = apply_slippage(_slippage_config(factor=0.001), 100.0, 1, is_entry=True)
        assert result == pytest.approx(100.1)

    def test_per_share_slippage_takes_priority_over_factor(self):
        result = apply_slippage(
            _slippage_config(per_share=0.02, factor=0.01), 100.0, 1, is_entry=True
        )
        assert result == pytest.approx(100.02)


class TestCalculateMetrics:
    def test_returns_standard_keys_all_finite(self):
        rng = np.random.default_rng(0)
        idx = pd.date_range("2024-01-01", periods=252, freq="D")
        returns = pd.Series(rng.normal(0.0005, 0.01, len(idx)), index=idx)
        bench = pd.Series(rng.normal(0.0003, 0.008, len(idx)), index=idx)
        metrics = calculate_metrics(returns, bench)
        expected = [
            "Total_Return",
            "Benchmark_Return",
            "Annual_Return",
            "CAGR",
            "Volatility",
            "Sharpe_Ratio",
            "Sortino_Ratio",
            "Max_Drawdown",
            "Calmar_Ratio",
            "Beta",
            "Alpha",
            "Exposure",
            "Win_Rate",
        ]
        for key in expected:
            assert key in metrics, f"missing metric key {key}"
        for key, value in metrics.items():
            assert np.isfinite(value), f"{key} is not finite: {value}"

    def test_empty_inputs_return_zero_without_raising(self):
        metrics = calculate_metrics(pd.Series(dtype=float), pd.Series(dtype=float))
        for value in metrics.values():
            assert value == 0.0

    def test_win_rate_accepts_list_of_records(self):
        idx = pd.date_range("2024-01-01", periods=60, freq="D")
        returns = pd.Series(0.001, index=idx)
        bench = pd.Series(0.001, index=idx)
        trades = [{"PnL": 5.0}, {"PnL": -2.0}, {"PnL": 3.0}]
        metrics = calculate_metrics(returns, bench, trades_df=trades)
        assert metrics["Win_Rate"] == pytest.approx(2 / 3)
