"""Typed subscription surface (spec `data-access` Data source protocol).

Verifies that a ``(instrument, kind, cadence)`` request resolves on both the
backtest root (``BacktestDataHandler``, replay of a pre-loaded frame) and the
live root (``SyntheticDataHandler``, live-looking source) to an identical
``Datatype`` — the same canonical columns and the same (naive-UTC) timestamp
normalization.
"""

from __future__ import annotations

import pandas as pd
import pytest

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.data import Datatype, Subscription
from quant.data.synthetic_data_handler import SyntheticDataHandler
from quant.instruments import EquityInstrument

# The built-in bar shape, resolved once for the assertions below.
_BARS = Datatype.resolve("bars", "1d")


def _bars(df: pd.DatetimeIndex) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Open": 1.0,
            "High": 2.0,
            "Low": 0.5,
            "Close": 1.5,
            "Volume": 1000,
        },
        index=df,
    )


def test_bars_subscription_resolves_identical_shape_on_both_roots() -> None:
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, kind="bars", cadence="1d")
    assert sub.kind == "bars"
    assert sub.key() == ("paper", "SPY", "bars", "1d")

    # The request is answered by the source, not by a module constant: both
    # roots resolve the same datatype for the same subscription.
    live_dt = SyntheticDataHandler(days=300).datatype_for(sub)
    backtest_dt = BacktestDataHandler(
        _bars(pd.date_range("2023-06-01", periods=300, freq="B")),
        _bars(pd.date_range("2023-06-01", periods=300, freq="B")),
        "1d",
        "1d",
    ).datatype_for(sub)
    assert live_dt == backtest_dt
    assert live_dt.columns == Datatype.resolve("bars", "1d").columns

    start, end = "2023-06-01", "2023-07-01"

    # live root: the synthetic source answers from its generated series.
    live = SyntheticDataHandler(days=300).get_data(sub, start, end)

    # backtest root: replay of a pre-loaded daily frame for the same cadence.
    idx = pd.date_range("2023-06-01", periods=300, freq="B")
    backtest = BacktestDataHandler(_bars(idx), _bars(idx), "1d", "1d").get_data(
        sub, start, end
    )

    assert not live.empty
    assert not backtest.empty
    # identical canonical columns on both roots.
    assert list(live.columns) == list(_BARS.columns)
    assert list(backtest.columns) == list(_BARS.columns)
    assert list(live.columns) == list(backtest.columns)
    # identical timestamp normalization (both naive, no tz).
    assert live.index.tz is None
    assert backtest.index.tz is None
    assert isinstance(live.index, pd.DatetimeIndex)
    assert isinstance(backtest.index, pd.DatetimeIndex)


def test_backtest_out_of_range_subscription_returns_empty() -> None:
    idx = pd.date_range("2023-06-01", periods=30, freq="B")
    h = BacktestDataHandler(_bars(idx), _bars(idx), "1d", "1d")
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, kind="bars", cadence="1d")
    out = h.get_data(sub, "2025-01-01", "2025-02-01")  # beyond pre-loaded window
    assert out.empty


def test_source_rejects_a_kind_it_does_not_serve() -> None:
    """A source refuses an unserved kind rather than serving bars for it."""
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    quotes = Subscription(instrument=instrument, kind="quotes", cadence="1d")
    synth = SyntheticDataHandler()

    assert synth.kinds == ("bars",)
    with pytest.raises(ValueError, match="quotes"):
        synth.datatype_for(quotes)
    with pytest.raises(ValueError, match="quotes"):
        synth.get_data(quotes, "2023-06-01", "2023-07-01")


def test_unknown_kind_has_no_built_in_shape() -> None:
    with pytest.raises(ValueError, match="unknown data kind"):
        Datatype.resolve("open_interest", "1d")


def test_seeded_buffer_replays_without_reparse() -> None:
    # A seeded subscription buffer is replayed by index window (no re-parse of
    # source data), and an out-of-range window returns empty without raising.
    idx = pd.date_range("2023-06-01", periods=60, freq="B")
    df = _bars(idx)
    h = BacktestDataHandler(pd.DataFrame(), pd.DataFrame(), "unused", "1d")
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, kind="bars", cadence="1d")
    h.seed(sub, df)

    win = h.get_data(sub, "2023-06-05", "2023-06-15")
    assert not win.empty
    assert list(win.columns) == list(_BARS.columns)

    # Beyond the seeded window the replay returns an empty stream, no raise.
    out_of_range = h.get_data(sub, "2025-01-01", "2025-02-01")
    assert out_of_range.empty


def test_unseeded_cadence_still_resolves_from_preloaded_frame() -> None:
    idx = pd.date_range("2023-06-01", periods=60, freq="B")
    df = _bars(idx)
    h = BacktestDataHandler(df, df, "1d", "1d")
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, kind="bars", cadence="1d")
    out = h.get_data(sub, "2023-06-01", "2023-06-10")
    assert not out.empty
    assert list(out.columns) == list(_BARS.columns)


# ===========================================================================
# Synthetic bounds (P0.7) — canonicalized like the live handler
# ===========================================================================


def test_synthetic_bounds_accept_tz_aware_callers() -> None:
    """``SyntheticDataHandler.get_data`` canonicalizes caller bounds via
    ``parse_naive_utc`` — a tz-aware (UTC) range must slice the naive index
    instead of raising or mis-slicing (the live handler's convention)."""
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, kind="bars", cadence="1d")
    h = SyntheticDataHandler(days=60)

    start = pd.Timestamp("2023-06-01", tz="UTC")
    end = pd.Timestamp("2023-06-15", tz="UTC")
    win = h.get_data(sub, start, end)

    assert not win.empty
    assert list(win.columns) == list(_BARS.columns)
    # The served frame stays naive-UTC; the window respects the caller range.
    assert win.index.tz is None
    assert win.index.min() >= pd.Timestamp("2023-06-01")
    assert win.index.max() <= pd.Timestamp("2023-06-15")


def test_datatype_check_fast_path_returns_canonical_frame_unchanged() -> None:
    """A frame already in canonical column order is returned without a copy.

    The no-copy fast path is the hot-path win for per-read window serving; the
    reordering and the missing-column raise must stay intact for every other
    frame (reordered columns, absent columns).
    """
    b = _bars(pd.date_range("2024-01-02", periods=2, freq="B"))
    assert list(b.columns) == list(_BARS.columns)
    assert _BARS.check(b) is b  # identity: no projection copy

    reordered = b[["Close", "Open", "High", "Low", "Volume"]]
    projected = _BARS.check(reordered)
    assert list(projected.columns) == list(_BARS.columns)
    assert projected is not reordered


def test_datatype_check_keeps_extra_columns_the_feed_publishes() -> None:
    """A superset frame passes: canonical columns first, extras carried after.

    Carrying extras is what lets the data surface grow (the tradable
    ``Raw_Close`` today, anything later) without editing the normalizer, so a
    feed that publishes more than OHLCV keeps it in one read.
    """
    datatype = Datatype.resolve("bars", "1d")
    b = _bars(pd.date_range("2024-01-02", periods=2, freq="B"))
    wider = b.copy()
    wider["Raw_Close"] = wider["Close"]
    wider["AdjClose"] = wider["Close"]

    out = datatype.check(wider[["Raw_Close", *datatype.columns, "AdjClose"]])
    assert list(out.columns) == [*datatype.columns, "Raw_Close", "AdjClose"]
    assert out["Raw_Close"].equals(wider["Raw_Close"])
    # Already in canonical-plus-extras order: the hot path copies nothing.
    assert datatype.check(out) is out


def test_datatype_check_keeps_missing_column_raise() -> None:
    missing = _bars(pd.date_range("2024-01-02", periods=2, freq="B")).drop(
        columns=["Volume"]
    )
    with pytest.raises(KeyError, match="Volume"):
        Datatype.resolve("bars", "1d").check(missing)
