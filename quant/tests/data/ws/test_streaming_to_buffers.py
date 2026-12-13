"""Stream producers → bounded per-feed store → ``get_data(feed, ...)``.

Verifies the data seam's producer path: seeded history lands in the bounded
per-feed store, stream producers push settled bars into that store (never
fulfilling decision reads directly), partial bars are never served, and the
``get_data(feed, ...)`` window read over the store carries the identical
typed shape as the backtest replay of the same rows.
"""

from __future__ import annotations

import pandas as pd

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.data import BARS_COLUMNS, Feed
from quant.data.ws import MemBarsAggregator

_SPY = Feed(symbol="SPY", venue="paper", cadence="1h")
_SPY_1D = Feed(symbol="SPY", venue="paper", cadence="1d")


def _bars(idx: pd.DatetimeIndex, close=100.0) -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Open": close - 1.0,
            "High": close + 1.0,
            "Low": close - 2.0,
            "Close": [close + 0.5] * len(idx),
            "Volume": [1_000_000] * len(idx),
        },
        index=idx,
    )


def test_seed_then_stream_edge_fulfills_feed() -> None:
    agg = MemBarsAggregator()
    idx = pd.date_range("2024-01-02 14:00", periods=3, freq="1h")  # UTC = ET+5
    agg.seed_feed(_SPY, _bars(idx))

    seeded = agg.feed_window(_SPY, idx[0], idx[-1])
    assert list(seeded.columns) == list(BARS_COLUMNS)
    assert seeded.index.tz is None
    assert list(seeded.index) == list(idx)

    # The live stream (a warm producer) supplies the edge as a settled bar
    # beyond the seed, appended into the same per-feed store.
    edge = idx[-1] + pd.Timedelta(hours=1)
    agg.append_settled(
        _SPY, timestamp=edge, open=100, high=103, low=97, close=102, volume=2_000_000
    )
    after = agg.feed_window(_SPY, idx[0], edge)
    assert after.index[-1] == edge
    assert len(after) == 4

    # Stale/duplicate appends never regress the store tail (idempotent).
    agg.append_settled(
        _SPY, timestamp=edge, open=999, high=999, low=999, close=999, volume=0
    )
    reread = agg.feed_window(_SPY, idx[0], edge)
    assert len(reread) == 4
    assert reread["Close"].iloc[-1] == 102


def test_partial_bars_never_served() -> None:
    agg = MemBarsAggregator()
    idx = pd.date_range("2024-01-02 14:00", periods=2, freq="1h")
    agg.seed_feed(_SPY, _bars(idx))
    # A not-yet-settled future hour must not appear in reads.
    window = agg.feed_window(_SPY, idx[0], idx[-1] + pd.Timedelta(hours=1))
    assert len(window) == 2


def test_stream_and_replay_share_identical_shape() -> None:
    idx = pd.date_range("2024-01-02", periods=3, freq="D")  # daily naive UTC
    df = _bars(idx)

    # backtest root: replay of the pre-loaded daily frame. The handler trims the
    # still-incomplete trailing daily bar, returning the completed rows.
    backtest = BacktestDataHandler(df, df, "1d", "1d").get_data(
        _SPY_1D, idx[0], idx[-1]
    )

    # live root: seeded per-feed store holding the same completed rows, plus a
    # settled edge bar the backtest cannot yet see (stream producers append
    # settled bars into the store; the ``get_data(feed, ...)`` window read
    # serves them — the producer never fulfills reads directly).
    agg = MemBarsAggregator()
    agg.seed_feed(_SPY_1D, df)
    edge = idx[-1] + pd.Timedelta(days=1)
    agg.append_settled(
        _SPY_1D, timestamp=edge, open=100, high=103, low=97, close=102, volume=2
    )
    live = agg.feed_window(_SPY_1D, idx[0], idx[-1])

    # identical typed shape on the shared completed rows: same canonical columns,
    # both naive-UTC datetimes, and identical OHLCV history.
    assert list(live.columns) == list(backtest.columns) == list(BARS_COLUMNS)
    assert live.index.tz is None and backtest.index.tz is None
    assert isinstance(live.index, pd.DatetimeIndex)
    assert isinstance(backtest.index, pd.DatetimeIndex)
    shared = live.iloc[: len(backtest)]
    assert list(shared.index) == list(backtest.index)
    assert (shared.to_numpy(dtype=float) == backtest.to_numpy(dtype=float)).all()
