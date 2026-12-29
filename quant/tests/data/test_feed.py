"""The decision feed: a handler pushes frames, a strategy never walks a grid.

A feed yields one decision frame per settled bar, ascending, each ending at the
bars that had closed by the event's stamp. The backtest replay source and the
synthetic fixture replay the series they hold with the same closed-bar rule, so
a recorded run previews the live feed; the live handler bridges each bucket its
aggregator settles onto the consumer's event loop instead of making the
consumer poll.
"""

from __future__ import annotations

import asyncio
import threading
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.data.bars import BARS_COLUMNS
from quant.data.synthetic_data_handler import SyntheticDataHandler
from quant.data.ws.protocols import MinuteBar
from quant.instruments import EquityInstrument
from quant.utils.time import closed_bar_asof

_SPY = EquityInstrument(symbol="SPY", venue="paper")
_ONE_HOUR = pd.Timedelta(hours=1)


def _hourly_bars(periods: int = 14, start: str = "2024-01-02 08:00") -> pd.DataFrame:
    idx = pd.date_range(start, periods=periods, freq="1h")
    close = 100.0 + pd.RangeIndex(periods).astype(float)
    return pd.DataFrame(
        {
            "Open": close - 0.5,
            "High": close + 1.0,
            "Low": close - 1.0,
            "Close": close,
            "Volume": 1_000.0,
        },
        index=idx,
    )


def _replay(frame: pd.DataFrame, cadence: str = "1h") -> BacktestDataHandler:
    return BacktestDataHandler(frames={("SPY", "bars", cadence): frame})


async def _collect(feed) -> list[tuple[pd.DataFrame, pd.Timestamp]]:
    return [item async for item in feed]


async def _first(feed) -> tuple[pd.DataFrame, pd.Timestamp]:
    return await feed.__anext__()


def test_backtest_feed_yields_one_item_per_settled_bar_in_order() -> None:
    frame = _hourly_bars()
    handler = _replay(frame)
    since = frame.index[8]
    lookback = pd.Timedelta(hours=4)

    items = asyncio.run(
        _collect(handler.feed(_SPY, "bars", "1h", lookback=lookback, since=since))
    )

    assert len(items) == len(frame) - 8
    for event, (out, stamp) in zip(frame.index[8:], items, strict=True):
        # The stamp is the event's decision instant; the frame trails it by the
        # closed-bar rule.
        assert stamp == event
        closed = closed_bar_asof(event, "1h")
        expected = handler.get_data(_SPY, "bars", "1h", closed - lookback, closed)
        pd.testing.assert_frame_equal(out, expected)
        assert list(out.index) == [
            closed - pd.Timedelta(hours=4),
            closed - pd.Timedelta(hours=3),
            closed - pd.Timedelta(hours=2),
            closed - pd.Timedelta(hours=1),
        ]
    assert [stamp for _, stamp in items] == sorted(stamp for _, stamp in items)


def test_feed_since_bounds_events_but_keeps_their_history() -> None:
    frame = _hourly_bars()
    handler = _replay(frame)
    since = frame.index[8]

    items = asyncio.run(
        _collect(
            handler.feed(
                _SPY, "bars", "1h", lookback=_ONE_HOUR, since=pd.Timestamp(since)
            )
        )
    )

    assert len(items) == len(frame) - 8
    assert items[0][1] == since
    # The first event is at ``since``, and its frame already carries the bars
    # that closed before the run started: a consumer needs no warmup read.
    assert items[0][0].index[0] == closed_bar_asof(since, "1h") - _ONE_HOUR
    assert items[0][0].index[0] < since


def test_feed_lookback_bounds_the_history_each_frame_carries() -> None:
    frame = _hourly_bars()
    handler = _replay(frame)
    since = frame.index[8]

    short = asyncio.run(
        _collect(
            handler.feed(
                _SPY, "bars", "1h", lookback=_ONE_HOUR, since=pd.Timestamp(since)
            )
        )
    )
    long = asyncio.run(
        _collect(
            handler.feed(
                _SPY,
                "bars",
                "1h",
                lookback=pd.Timedelta(hours=4),
                since=pd.Timestamp(since),
            )
        )
    )

    assert len(short[0][0]) == 1
    assert len(long[0][0]) == 4
    assert long[0][0].index[0] == short[0][0].index[0] - pd.Timedelta(hours=3)


def test_synthetic_feed_matches_the_backtest_replay_for_the_same_series() -> None:
    synthetic = SyntheticDataHandler(days=300)
    series = synthetic.get_data(_SPY, "bars", "1d", "2000-01-01", "2030-12-31")
    replay = _replay(series, cadence="1d")
    since = "2023-07-03"
    lookback = pd.Timedelta(days=10)

    synthetic_items = asyncio.run(
        _collect(synthetic.feed(_SPY, "bars", "1d", lookback=lookback, since=since))
    )
    replay_items = asyncio.run(
        _collect(replay.feed(_SPY, "bars", "1d", lookback=lookback, since=since))
    )

    assert synthetic_items
    assert len(synthetic_items) == len(replay_items)
    for pushed, replayed in zip(synthetic_items, replay_items, strict=True):
        pd.testing.assert_frame_equal(pushed[0], replayed[0])
        assert pushed[1] == replayed[1]


def test_feed_refuses_a_kind_the_source_does_not_serve() -> None:
    handler = _replay(_hourly_bars())
    with pytest.raises(ValueError, match="quotes"):
        asyncio.run(_first(handler.feed(_SPY, "quotes", "1h")))
    with pytest.raises(ValueError, match="quotes"):
        asyncio.run(_first(SyntheticDataHandler().feed(_SPY, "quotes", "1d")))


# ── live handler: a bucket settles, the feed is already waiting ────────────


@pytest.fixture(autouse=True)
def _stub_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ALPACA_API_KEY", "test_key")
    monkeypatch.setenv("ALPACA_API_SECRET", "test_secret")


@pytest.fixture()
def live_handler(tmp_path):
    with (
        patch("quant.data.data_handler.StockHistoricalDataClient") as stock_client,
        patch("quant.data.data_handler.OptionHistoricalDataClient") as option_client,
        patch("quant.data.data_handler.db.Historical") as databento_client,
    ):
        stock_client.return_value = MagicMock()
        option_client.return_value = MagicMock()
        databento_client.return_value = MagicMock()

        from quant.data.data_handler import AlpacaDataHandler

        handler = AlpacaDataHandler(cache_dir=str(tmp_path), provider="alpaca")
    # The live stream itself is not this test's subject: the aggregator is fed
    # by a background thread, exactly as the single writer thread feeds it live.
    handler._ensure_stream = lambda *args, **kwargs: None
    return handler


def _seed_quarter_hours(handler) -> pd.DataFrame:
    idx = pd.date_range("2026-01-05 13:00", periods=6, freq="15min")
    close = 100.5 + pd.RangeIndex(len(idx)).astype(float)
    frame = pd.DataFrame(
        {
            "Open": close - 0.5,
            "High": close + 1.0,
            "Low": close - 1.0,
            "Close": close,
            "Volume": 1_000.0,
            "symbol": "SPY",
        },
        index=idx,
    )
    for adjustment in ("all", "raw"):
        handler.seed_mem_bars("SPY", "15m", adjustment, frame)
    return frame


def _drive_bucket(handler, bucket_start: str) -> None:
    """Feed one bucket's minutes from a background (writer) thread."""
    for minute in range(15):
        stamp = pd.Timestamp(bucket_start) + pd.Timedelta(minutes=minute)
        handler._bars.on_minute(
            MinuteBar(
                symbol="SPY",
                timestamp=stamp,
                open=50.0,
                high=51.0,
                low=49.0,
                close=50.5,
                volume=10.0,
            ),
            interval="15m",
        )


async def _one_live_item(handler) -> tuple[pd.DataFrame, pd.Timestamp]:
    feed = handler.feed(_SPY, "bars", "15m", lookback=pd.Timedelta(hours=1))
    pending = asyncio.ensure_future(feed.__anext__())
    # One loop turn lets the feed register its listener and block on delivery
    # before the writer thread starts settling the bucket.
    await asyncio.sleep(0)
    assert len(handler._bars._listeners) == 1
    driver = threading.Thread(target=_drive_bucket, args=(handler, "2026-01-05 14:30"))
    driver.start()
    try:
        return await asyncio.wait_for(pending, timeout=5)
    finally:
        driver.join(timeout=5)
        await feed.aclose()


def test_live_feed_yields_a_frame_when_a_bucket_settles(live_handler) -> None:
    _seed_quarter_hours(live_handler)

    frame, stamp = asyncio.run(_one_live_item(live_handler))

    # The settled bucket is stamped 14:30 — that stamp is the decision instant —
    # and the frame ends at the bar closed by then, reaching back one lookback
    # hour.
    assert stamp == pd.Timestamp("2026-01-05 14:30")
    assert list(frame.index) == [
        pd.Timestamp("2026-01-05 13:15"),
        pd.Timestamp("2026-01-05 13:30"),
        pd.Timestamp("2026-01-05 13:45"),
        pd.Timestamp("2026-01-05 14:00"),
    ]
    assert frame["Close"].tolist() == [101.5, 102.5, 103.5, 104.5]
    assert list(frame.columns) == [*BARS_COLUMNS, "symbol"]
    # A closed feed leaves no listener behind in the aggregator.
    assert live_handler._bars._listeners == ()


def test_live_feed_refuses_a_cadence_the_stream_cannot_bucket(live_handler) -> None:
    with pytest.raises(ValueError, match="cannot feed"):
        asyncio.run(_first(live_handler.feed(_SPY, "bars", "1d")))


async def _live_frames(handler, buckets: list[str]) -> list[pd.DataFrame]:
    """Consume one live frame per bucket, settling each from a writer thread."""
    feed = handler.feed(_SPY, "bars", "15m", lookback=pd.Timedelta(hours=1))
    frames: list[pd.DataFrame] = []
    drivers: list[threading.Thread] = []
    try:
        for bucket in buckets:
            pending = asyncio.ensure_future(feed.__anext__())
            # One loop turn lets the generator block on delivery before the
            # writer thread starts settling the bucket.
            await asyncio.sleep(0)
            driver = threading.Thread(target=_drive_bucket, args=(handler, bucket))
            driver.start()
            drivers.append(driver)
            frame, stamp = await asyncio.wait_for(pending, timeout=5)
            assert stamp == pd.Timestamp(bucket)
            frames.append(frame)
        return frames
    finally:
        for driver in drivers:
            driver.join(timeout=5)
        await feed.aclose()


def test_live_feed_frames_match_the_backtest_replay_of_the_same_series(
    live_handler,
) -> None:
    seed = _seed_quarter_hours(live_handler)
    buckets = ["2026-01-05 14:30", "2026-01-05 14:45", "2026-01-05 15:00"]

    live = asyncio.run(_live_frames(live_handler, buckets))

    # The same series a replay would hold: the seeded history plus the three
    # buckets the writer thread rolled up (open 50, high 51, low 49, close 50.5,
    # 15 minutes x 10 volume).
    rolled = pd.DataFrame(
        {
            "Open": 50.0,
            "High": 51.0,
            "Low": 49.0,
            "Close": 50.5,
            "Volume": 150.0,
            "symbol": "SPY",
        },
        index=pd.DatetimeIndex(buckets),
    )
    series = pd.concat([seed, rolled]).sort_index()
    # The store serves microsecond-precision stamps; a replay of the same
    # series must carry the same index unit as the live frames.
    series.index = pd.DatetimeIndex(series.index).as_unit("us")
    replay = _replay(series, cadence="15m")
    replayed = asyncio.run(
        _collect(
            replay.feed(
                _SPY,
                "bars",
                "15m",
                lookback=pd.Timedelta(hours=1),
                since=pd.Timestamp(buckets[0]),
            )
        )
    )

    assert len(live) == len(replayed) == len(buckets)
    for pushed, (pulled, stamp) in zip(live, replayed, strict=True):
        pd.testing.assert_frame_equal(pushed, pulled)
        assert stamp in pd.DatetimeIndex(buckets)
    assert live_handler._bars._listeners == ()
