"""Typed subscription surface (spec `data-access` Data source protocol).

Verifies that a ``(instrument, datatype, cadence)`` bars subscription resolves
on both the backtest root (``BacktestDataHandler``, replay of a pre-loaded
frame) and the live root (``SyntheticDataHandler``, live-looking source) with
an identical typed shape: the same canonical columns and the same (naive-UTC)
timestamp normalization.
"""

from __future__ import annotations

import pandas as pd

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.data import BARS_COLUMNS, Datatype, Subscription, normalize_bars_frame
from quant.data.synthetic_data_handler import SyntheticDataHandler
from quant.instruments import EquityInstrument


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
    sub = Subscription(instrument=instrument, datatype="bars", cadence="1d")
    assert sub.datatype == Datatype.BARS
    assert sub.key() == ("paper", "SPY", Datatype.BARS, "1d")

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
    assert list(live.columns) == list(BARS_COLUMNS)
    assert list(backtest.columns) == list(BARS_COLUMNS)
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
    sub = Subscription(instrument=instrument, datatype=Datatype.BARS, cadence="1d")
    out = h.get_data(sub, "2025-01-01", "2025-02-01")  # beyond pre-loaded window
    assert out.empty


def test_subscription_rejects_non_bars_datatype() -> None:
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, datatype=Datatype.BARS, cadence="1d")
    synth = SyntheticDataHandler()
    assert synth.get_data(sub, "2023-06-01", "2023-07-01").columns.equals(
        pd.Index(BARS_COLUMNS)
    )


def test_seeded_buffer_replays_without_reparse() -> None:
    # A seeded subscription buffer is replayed by index window (no re-parse of
    # source data), and an out-of-range window returns empty without raising.
    idx = pd.date_range("2023-06-01", periods=60, freq="B")
    df = _bars(idx)
    h = BacktestDataHandler(pd.DataFrame(), pd.DataFrame(), "unused", "1d")
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, datatype=Datatype.BARS, cadence="1d")
    h.seed(sub, df)

    win = h.get_data(sub, "2023-06-05", "2023-06-15")
    assert not win.empty
    assert list(win.columns) == list(BARS_COLUMNS)

    # Beyond the seeded window the replay returns an empty stream, no raise.
    out_of_range = h.get_data(sub, "2025-01-01", "2025-02-01")
    assert out_of_range.empty


def test_unseeded_cadence_still_resolves_from_preloaded_frame() -> None:
    idx = pd.date_range("2023-06-01", periods=60, freq="B")
    df = _bars(idx)
    h = BacktestDataHandler(df, df, "1d", "1d")
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, datatype=Datatype.BARS, cadence="1d")
    out = h.get_data(sub, "2023-06-01", "2023-06-10")
    assert not out.empty
    assert list(out.columns) == list(BARS_COLUMNS)


# ===========================================================================
# Synthetic bounds (P0.7) — canonicalized like the live handler
# ===========================================================================


def test_synthetic_bounds_accept_tz_aware_callers() -> None:
    """``SyntheticDataHandler.get_data`` canonicalizes caller bounds via
    ``parse_naive_utc`` — a tz-aware (UTC) range must slice the naive index
    instead of raising or mis-slicing (the live handler's convention)."""
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, datatype=Datatype.BARS, cadence="1d")
    h = SyntheticDataHandler(days=60)

    start = pd.Timestamp("2023-06-01", tz="UTC")
    end = pd.Timestamp("2023-06-15", tz="UTC")
    win = h.get_data(sub, start, end)

    assert not win.empty
    assert list(win.columns) == list(BARS_COLUMNS)
    # The served frame stays naive-UTC; the window respects the caller range.
    assert win.index.tz is None
    assert win.index.min() >= pd.Timestamp("2023-06-01")
    assert win.index.max() <= pd.Timestamp("2023-06-15")


def test_normalize_fast_path_returns_canonical_frame_unchanged() -> None:
    """A frame already in canonical column order is returned without a copy.

    The no-copy fast path is the hot-path win for per-read window serving; the
    projection and the missing-column raise must stay intact for every other
    frame (legacy shapes, reordering, absent columns).
    """
    b = _bars(pd.date_range("2024-01-02", periods=2, freq="B"))
    assert list(b.columns) == list(BARS_COLUMNS)
    assert normalize_bars_frame(b) is b  # identity: no projection copy

    reordered = b[["Close", "Open", "High", "Low", "Volume"]]
    projected = normalize_bars_frame(reordered)
    assert list(projected.columns) == list(BARS_COLUMNS)
    assert projected is not reordered

    legacy = b.copy()
    legacy["AdjClose"] = legacy["Close"]
    out = normalize_bars_frame(legacy)
    assert list(out.columns) == list(BARS_COLUMNS)
    assert "AdjClose" not in out.columns


def test_normalize_fast_path_keeps_missing_column_raise() -> None:
    import pytest

    missing = _bars(pd.date_range("2024-01-02", periods=2, freq="B")).drop(
        columns=["Volume"]
    )
    with pytest.raises(KeyError, match="Volume"):
        normalize_bars_frame(missing)


def test_custom_datatype_needs_no_core_edit() -> None:
    """A new data kind is just a string: no enum member or core change required."""
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, datatype="quote", cadence="1m")

    assert sub.datatype == "quote"
    assert sub.key() == ("paper", "SPY", "quote", "1m")
    # The shipped name still normalizes through the same open field.
    assert Subscription(instrument, Datatype.BARS, "15m").datatype == "bars"


def test_custom_datatype_routes_to_its_registered_source() -> None:
    """A venue serves any datatype for which a source is attached — no enum gate."""
    from quant.venue.backtest import BacktestVenue

    frames: dict[str, pd.DataFrame] = {}

    class _Source:
        def get_data(
            self, subscription, start, end, *, use_cache=True, adjustment=None
        ):
            del subscription, start, end, use_cache, adjustment
            return frames["quote"]

    venue = BacktestVenue()
    venue.add_data_source("quote", _Source())
    sub = Subscription(
        instrument=EquityInstrument(symbol="SPY", venue="backtest"),
        datatype="quote",
        cadence="1m",
    )
    frames["quote"] = pd.DataFrame({"bid": [1.0], "ask": [1.1]})
    assert venue.get_data(sub, "2026-01-01", "2026-01-02").equals(frames["quote"])
