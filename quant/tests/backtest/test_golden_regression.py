"""Golden end-to-end regression for the unified ``Backtester``.

Freezes ``Backtester.run_backtest`` output for a deterministic, fully-offline
equity strategy driven through the reshaped declarative path (engine → author
body → backtest venue). Refactor layers must not change the frozen trade log /
equity curve; a deliberate behavior change regenerates the fixture with
``GOLDEN_REGENERATE=1`` and reviews the diff.

No network access: ``Backtester.data_handler`` is swapped for a synthetic
``FakeDataHandler`` (the Alpaca instance the constructor creates is inert — it
never fetches).
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pandas as pd
import pytest

from quant.backtest.backtester import Backtester

from .golden_fixtures import (
    END_DATE,
    START_DATE,
    TICKER,
    FakeDataHandler,
    GoldenEquityStrategy,
    make_config,
)

FIXTURE = Path(__file__).parent / "fixtures" / "golden_equity_daily.json"


def _run_once() -> dict:
    cfg = make_config()
    bt = Backtester(
        None,
        START_DATE,
        END_DATE,
        TICKER,
        initial_capital=cfg.INITIAL_CAPITAL,
        preload_days=cfg.PRE_LOAD_DAYS,
        data_delay=cfg.DATA_DELAY,
        slippage=cfg.BASE_SLIPPAGE_FACTOR,
        verbose=False,
        data_handler=FakeDataHandler(days=60),
        strategy_build=lambda env: GoldenEquityStrategy(cfg, bars=env.handlers["bars"]),
    )
    trades = bt.run_backtest()
    bt.compute_equity_curve()

    def _iso(v) -> str:
        return pd.Timestamp(v).isoformat()

    return {
        "trades": [
            {
                k: _iso(v) if isinstance(v, (pd.Timestamp,)) else v
                for k, v in row.items()
            }
            for row in trades.to_dict("records")
        ],
        "equity_curve": [[_iso(ts), float(val)] for ts, val in bt.equity_curve.items()],
        "final_equity": float(bt.equity_curve.iloc[-1]),
        "transcript": bt.records,
    }


@pytest.fixture(scope="module")
def golden_expected() -> dict:
    out = _run_once()
    if not FIXTURE.exists() or os.environ.get("GOLDEN_REGENERATE") == "1":
        FIXTURE.parent.mkdir(parents=True, exist_ok=True)
        FIXTURE.write_text(
            json.dumps(out, indent=2, sort_keys=True, default=str) + "\n"
        )
    return json.loads(FIXTURE.read_text())


def test_trade_log_matches_golden(golden_expected):
    actual = _run_once()
    assert actual["trades"] == golden_expected["trades"]


def test_equity_curve_matches_golden(golden_expected):
    actual = _run_once()
    assert actual["equity_curve"] == golden_expected["equity_curve"]


def test_run_is_deterministic():
    assert _run_once() == _run_once()


def test_final_equity_matches_golden(golden_expected):
    actual = _run_once()
    assert actual["final_equity"] == pytest.approx(
        golden_expected["final_equity"], abs=1e-9
    )


def test_transcript_is_recorded_and_deterministic():
    """The strategy run records a deterministic (fetch+body+venue) record set."""
    first = _run_once()
    assert first["transcript"], "the run must record decision entries"
    assert _run_once()["transcript"] == first["transcript"]


def test_realized_fallback_dedupes_same_timestamp_trades() -> None:
    """Trades closing at the same instant collapse to one equity point.

    The realized-only fallback previously appended one label per trade — two
    trades with the same ExitTime produced duplicate index labels that break
    the ``.resample("D").last().ffill()`` consumers of the curve.
    """

    class _NoDaily(FakeDataHandler):
        """Fails every daily fetch so compute_equity_curve takes the fallback."""

        def get_data(self, instrument, kind, cadence, start, end, use_cache=True):
            raise RuntimeError("daily unavailable")

    cfg = make_config()
    bt = Backtester(
        GoldenEquityStrategy(cfg),
        START_DATE,
        END_DATE,
        TICKER,
        initial_capital=cfg.INITIAL_CAPITAL,
        preload_days=cfg.PRE_LOAD_DAYS,
        data_delay=cfg.DATA_DELAY,
        slippage=cfg.BASE_SLIPPAGE_FACTOR,
        verbose=False,
        data_handler=_NoDaily(days=60),
    )
    bt.trade_log = [
        {
            "EntryTime": pd.Timestamp("2024-01-02 10:00"),
            "ExitTime": pd.Timestamp("2024-01-05 14:30"),
            "PnL": 100.0,
            "Signal": "s",
        },
        {
            "EntryTime": pd.Timestamp("2024-01-03 11:00"),
            "ExitTime": pd.Timestamp("2024-01-05 14:30"),
            "PnL": 50.0,
            "Signal": "s",
        },
    ]

    bt.compute_equity_curve()

    curve = bt.equity_curve
    # One index label for the shared exit instant, folding both trades' PnL.
    assert curve.index.is_unique
    exit_point = curve.loc[pd.Timestamp("2024-01-05 14:30")]
    assert exit_point == pytest.approx(cfg.INITIAL_CAPITAL + 150.0)
    # The resample/ffill chain that previously hit the duplicate label works.
    daily = curve.resample("D").last().ffill()
    assert daily.iloc[-1] == pytest.approx(cfg.INITIAL_CAPITAL + 150.0)
    assert daily.index.is_unique


def test_realized_fallback_dedupes_start_date_exit() -> None:
    """A trade closing exactly at ``start_date`` folds into the anchor point.

    The fallback previously prepended the initial-capital anchor at
    ``start_date`` AND appended the same ``start_date`` label from a same-time
    exit, producing a duplicate index. The anchor must live in the same map so
    the same-time exit overwrites it and the index stays unique.
    """

    class _NoDaily(FakeDataHandler):
        """Fails every daily fetch so compute_equity_curve takes the fallback."""

        def get_data(self, instrument, kind, cadence, start, end, use_cache=True):
            raise RuntimeError("daily unavailable")

    cfg = make_config()
    bt = Backtester(
        GoldenEquityStrategy(cfg),
        START_DATE,
        END_DATE,
        TICKER,
        initial_capital=cfg.INITIAL_CAPITAL,
        preload_days=cfg.PRE_LOAD_DAYS,
        data_delay=cfg.DATA_DELAY,
        slippage=cfg.BASE_SLIPPAGE_FACTOR,
        verbose=False,
        data_handler=_NoDaily(days=60),
    )
    start = pd.Timestamp(START_DATE)
    bt.trade_log = [
        {
            "EntryTime": start - pd.Timedelta(days=1),
            "ExitTime": start,
            "PnL": 25.0,
            "Signal": "s",
        }
    ]

    bt.compute_equity_curve()

    curve = bt.equity_curve
    assert curve.index.is_unique
    # The sole point is the anchor with the same-instant trade folded in.
    assert len(curve) == 1
    assert curve.iloc[0] == pytest.approx(cfg.INITIAL_CAPITAL + 25.0)
    assert curve.resample("D").last().ffill().index.is_unique
