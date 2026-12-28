"""The data read surface: no declaration, and one resolved shape per read.

A strategy names its series at the call site — ``get_data(instrument, kind,
cadence, start, end)`` — so nothing is declared on a config and nothing is
pre-loaded on the strategy's behalf. This module pins that surface on both roots
(the backtest replay source and the synthetic live-looking source) plus the
datatype checks that replace the old shared column constant.
"""

from __future__ import annotations

import pandas as pd
import pytest

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.data import BARS_COLUMNS, validate_bars
from quant.data.synthetic_data_handler import SyntheticDataHandler
from quant.instruments import EquityInstrument
from quant.utils.time import closed_bar_asof

_SPY = EquityInstrument(symbol="SPY", venue="paper")


def _bars_frame(idx: pd.DatetimeIndex) -> pd.DataFrame:
    return pd.DataFrame(
        {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 1000},
        index=idx,
    )


def test_both_roots_answer_the_same_read_with_the_same_shape() -> None:
    start, end = "2023-06-01", "2023-07-01"
    idx = pd.date_range("2023-06-01", periods=300, freq="B")

    live = SyntheticDataHandler(days=300).get_data(_SPY, "bars", "1d", start, end)
    backtest = BacktestDataHandler(
        frames={("SPY", "bars", "1d"): _bars_frame(idx)}
    ).get_data(_SPY, "bars", "1d", start, end)

    assert not live.empty and not backtest.empty
    assert list(live.columns) == list(backtest.columns) == list(BARS_COLUMNS)
    assert live.index.tz is None
    assert backtest.index.tz is None


def test_out_of_range_read_is_empty() -> None:
    idx = pd.date_range("2023-06-01", periods=30, freq="B")
    h = BacktestDataHandler(frames={("SPY", "bars", "1d"): _bars_frame(idx)})
    out = h.get_data(_SPY, "bars", "1d", "2025-01-01", "2025-02-01")
    assert out.empty


def test_a_read_with_nothing_to_serve_raises() -> None:
    """A mis-wired run fails loudly rather than looking like an empty series."""
    with pytest.raises(ValueError, match="nothing to serve"):
        BacktestDataHandler().get_data(_SPY, "bars", "1d", "2024-01-01", "2024-01-02")


def test_seeded_buffer_replays_without_reparse() -> None:
    idx = pd.date_range("2023-06-01", periods=60, freq="B")
    h = BacktestDataHandler(frames={("SPY", "bars", "1d"): _bars_frame(idx)})

    win = h.get_data(_SPY, "bars", "1d", "2023-06-05", "2023-06-15")
    assert not win.empty
    assert list(win.columns) == list(BARS_COLUMNS)


def test_intraday_read_excludes_the_still_open_bar() -> None:
    """A bar still open at *end* is never served — the closed-bar rule."""
    idx = pd.date_range("2024-06-03 13:30", periods=6, freq="15min")
    h = BacktestDataHandler(frames={("SPY", "bars", "15m"): _bars_frame(idx)})
    end = pd.Timestamp("2024-06-03 14:07:00")  # 10:07 ET, 10:00 bar still open

    out = h.get_data(_SPY, "bars", "15m", idx[0], end)
    assert out.index[-1] == closed_bar_asof(end, "15m")
    assert pd.Timestamp("2024-06-03 14:00:00") not in out.index


def test_synthetic_bounds_accept_tz_aware_callers() -> None:
    h = SyntheticDataHandler(days=60)
    win = h.get_data(
        _SPY,
        "bars",
        "1d",
        pd.Timestamp("2023-06-01", tz="UTC"),
        pd.Timestamp("2023-06-15", tz="UTC"),
    )
    assert not win.empty
    assert win.index.tz is None
    assert win.index.max() <= pd.Timestamp("2023-06-15")


def test_a_source_refuses_a_kind_it_does_not_serve() -> None:
    synth = SyntheticDataHandler()
    assert synth.kinds == ("bars",)
    with pytest.raises(ValueError, match="quotes"):
        synth.get_data(_SPY, "quotes", "1d", "2023-06-01", "2023-07-01")


def test_datatype_check_reorders_and_keeps_extras() -> None:
    b = _bars_frame(pd.date_range("2024-01-02", periods=2, freq="B"))
    assert validate_bars(b) is b  # identity: no projection copy

    reordered = b[["Close", "Open", "High", "Low", "Volume"]]
    projected = validate_bars(reordered)
    assert list(projected.columns) == list(BARS_COLUMNS)
    assert projected is not reordered

    wider = b.copy()
    wider["Raw_Close"] = wider["Close"]
    out = validate_bars(wider[["Raw_Close", *BARS_COLUMNS]])
    assert list(out.columns) == [*BARS_COLUMNS, "Raw_Close"]
    assert validate_bars(out) is out


def test_datatype_check_raises_on_a_missing_column() -> None:
    missing = _bars_frame(pd.date_range("2024-01-02", periods=2, freq="B")).drop(
        columns=["Volume"]
    )
    with pytest.raises(KeyError, match="Volume"):
        validate_bars(missing)
