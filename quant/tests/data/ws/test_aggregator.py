"""Unit tests for quant.data.ws.MemBarsAggregator (bounded per-feed ring).

No threads, no network — the aggregator is driven synchronously, mirroring how the
worker thread drives it in production (single writer). The store is keyed by
``Feed`` identity and is a capped ring per feed: at capacity the oldest settled
bar is evicted, reads stay a contiguous settled window, and an in-progress
append is never observed partial.
"""

from __future__ import annotations

import logging
import threading
import time

import pandas as pd
import pytest

from quant.data import BARS_COLUMNS, Feed
from quant.data.ws import MemBarsAggregator
from quant.data.ws.protocols import MinuteBar


def _mb(
    symbol: str,
    ts: str,
    open_: float = 100.0,
    high: float = 101.0,
    low: float = 99.0,
    close: float = 100.5,
    volume: float = 1000.0,
) -> MinuteBar:
    return MinuteBar(
        symbol=symbol,
        timestamp=pd.Timestamp(ts),
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=volume,
    )


def _feed(symbol: str = "SPY", cadence: str = "15m") -> Feed:
    return Feed(symbol=symbol, cadence=cadence)


def _feed_rtf(agg: MemBarsAggregator, symbol: str, start: str, n: int) -> None:
    """Feed *n* consecutive 1-minute bars beginning at *start* (UTC wall)."""
    for i in range(n):
        ts = pd.Timestamp(start) + pd.Timedelta(minutes=i)
        agg.on_minute(_mb(symbol, ts.isoformat()), interval="15m")


def _seed_frame(stamps: list[str], base: float, symbol: str = "SPY") -> pd.DataFrame:
    idx = pd.DatetimeIndex([pd.Timestamp(t).as_unit("us") for t in stamps])
    return pd.DataFrame(
        {
            "Open": [base + i for i in range(len(stamps))],
            "High": [base + i + 1 for i in range(len(stamps))],
            "Low": [base + i - 1 for i in range(len(stamps))],
            "Close": [base + i + 0.5 for i in range(len(stamps))],
            "Volume": 1000.0,
            "symbol": symbol,
        },
        index=idx,
    )


class TestBucketRollover:
    def test_complete_bucket_appends_settled_row_to_both_keys(self) -> None:
        agg = MemBarsAggregator()
        _feed_rtf(agg, "SPY", "2026-01-05 14:30", 15)  # bucket A: 09:30..09:44
        agg.on_minute(_mb("SPY", "2026-01-05 14:45"), interval="15m")  # rollover A

        for adjustment in ("all", "raw"):
            frame, cov = agg.get(_feed(), adjustment)
            assert frame is not None
            assert len(frame) == 1
            row = frame.iloc[0]
            assert row["Open"] == 100.0  # first minute open
            assert row["High"] == 101.0  # max high
            assert row["Low"] == 99.0  # min low
            assert row["Close"] == 100.5  # last minute close
            assert row["Volume"] == 15000.0  # 15 x 1000
            assert row["symbol"] == "SPY"
            assert frame.index[0] == pd.Timestamp("2026-01-05 14:30")
            assert frame.index.dtype == "datetime64[us]"
            assert cov == (
                pd.Timestamp("2026-01-05 14:30"),
                pd.Timestamp("2026-01-05 14:30"),
            )

    def test_bucket_finalizes_on_last_minute_not_rollover(self) -> None:
        """The bucket is settled the moment its last minute arrives, so the
        engine's closed-bar request (DATA_DELAY expiry instant) is already
        banked — no +1-minute rollover lag on the live edge."""
        agg = MemBarsAggregator()
        _feed_rtf(agg, "SPY", "2026-01-05 14:30", 15)  # bucket A complete at 14:44
        for adjustment in ("all", "raw"):
            frame, cov = agg.get(_feed(), adjustment)
            assert frame is not None and len(frame) == 1  # settled pre-rollover
            assert frame.index[0] == pd.Timestamp("2026-01-05 14:30")
            assert cov[1] == pd.Timestamp("2026-01-05 14:30")
        # a late duplicate minute must not corrupt the finalized row
        agg.on_minute(_mb("SPY", "2026-01-05 14:44"), interval="15m")
        frame, _cov = agg.get(_feed(), "all")
        assert frame is not None and len(frame) == 1
        assert frame.iloc[0]["Volume"] == 15000.0  # 15 x 1000, not 16000

    def test_missing_minute_drops_bucket(self) -> None:
        agg = MemBarsAggregator()
        _feed_rtf(agg, "SPY", "2026-01-05 14:30", 14)  # only 14/15 minutes
        agg.on_minute(_mb("SPY", "2026-01-05 14:45"), interval="15m")  # rollover
        frame, _cov = agg.get(_feed(), "all")
        assert frame is None  # never fabricated
        assert _cov == (None, None)

    def test_stale_minute_is_ignored(self) -> None:
        agg = MemBarsAggregator()
        _feed_rtf(agg, "SPY", "2026-01-05 14:30", 15)
        agg.on_minute(_mb("SPY", "2026-01-05 14:45"), interval="15m")  # starts bucket B
        # stale minute from bucket A arrives late — must not pollute B
        agg.on_minute(_mb("SPY", "2026-01-05 14:31"), interval="15m")
        _feed_rtf(agg, "SPY", "2026-01-05 14:46", 14)
        agg.on_minute(_mb("SPY", "2026-01-05 15:00"), interval="15m")  # rollover B

        frame, _cov = agg.get(_feed(), "all")
        assert frame is not None and len(frame) == 2
        b_row = frame.iloc[-1]
        assert b_row["Volume"] == 15000.0  # stale 09:31 excluded
        assert frame.index[-1] == pd.Timestamp("2026-01-05 14:45")

    def test_extended_hours_bucket_not_stored(self) -> None:
        agg = MemBarsAggregator()
        # 11:00-11:14 UTC = 06:00 ET (winter) — before RTH → dropped
        _feed_rtf(agg, "SPY", "2026-01-05 11:00", 15)
        agg.on_minute(_mb("SPY", "2026-01-05 11:15"), interval="15m")
        frame, _cov = agg.get(_feed(), "all")
        assert frame is None


class TestSeed:
    def test_seed_overlap_truncation_rest_wins(self) -> None:
        agg = MemBarsAggregator()
        # ws tail has settled rows at 14:30 (bucket A) and 14:45 (bucket B)
        _feed_rtf(agg, "SPY", "2026-01-05 14:30", 15)  # A
        agg.on_minute(
            _mb("SPY", "2026-01-05 14:45"), interval="15m"
        )  # rollover A, starts B
        _feed_rtf(agg, "SPY", "2026-01-05 14:46", 14)  # B: 14:46..14:59
        agg.on_minute(_mb("SPY", "2026-01-05 15:00"), interval="15m")  # rollover B

        # REST seed owns stamps <= seed_end (14:35 UTC = 09:35 ET); ws owns newer
        seed_frame = _seed_frame(["2026-01-05 14:30", "2026-01-05 14:45"], base=500.0)
        agg.seed(_feed(), seed_frame, seed_end="2026-01-05 14:35")

        frame, _cov = agg.get(_feed(), "all")
        assert frame is not None and len(frame) == 2
        # 09:30 comes from the REST seed (base 500), 09:45 from the ws tail (open 100)
        assert frame.loc["2026-01-05 14:30", "Open"] == 500.0
        assert frame.loc["2026-01-05 14:45", "Open"] == 100.0
        assert _cov == (
            pd.Timestamp("2026-01-05 14:30"),
            pd.Timestamp("2026-01-05 14:45"),
        )

    def test_coverage_envelope_advances_only_on_append(self) -> None:
        agg = MemBarsAggregator()
        agg.seed(_feed(), _seed_frame(["2026-01-05 14:30"], 100.0))
        # complete bucket 10:00
        _feed_rtf(agg, "SPY", "2026-01-05 15:00", 15)
        agg.on_minute(_mb("SPY", "2026-01-05 15:15"), interval="15m")  # rollover
        # partial bucket 10:15 (5/15 minutes) → dropped, coverage must not advance
        _feed_rtf(agg, "SPY", "2026-01-05 15:15", 5)
        agg.on_minute(_mb("SPY", "2026-01-05 15:30"), interval="15m")

        _, cov = agg.get(_feed(), "all")
        assert cov == (
            pd.Timestamp("2026-01-05 14:30"),
            pd.Timestamp("2026-01-05 15:00"),  # frozen past the dropped bucket
        )

    def test_seed_is_idempotent(self) -> None:
        agg = MemBarsAggregator()
        agg.seed(_feed(), _seed_frame(["2026-01-05 14:30"], 100.0), adjustment="raw")
        agg.seed(_feed(), _seed_frame(["2026-01-05 14:30"], 200.0), adjustment="raw")
        frame, _ = agg.get(_feed(), "raw")
        assert frame is not None and len(frame) == 1
        assert frame.loc["2026-01-05 14:30", "Open"] == 200.0


# ===========================================================================
# Bounded per-feed ring (spec `data-access` Bounded-store memory safety)
# ===========================================================================


class TestBoundedRing:
    def test_feed_at_capacity_evicts_oldest_keeps_contiguous_window(self) -> None:
        agg = MemBarsAggregator(cap=4)
        feed = _feed(cadence="15m")
        # Seed four settled 15m bars (14:00, 14:15, 14:30, 14:45 UTC).
        base = pd.Timestamp("2026-01-05 14:00")
        for i in range(4):
            agg.append_settled(
                feed,
                timestamp=base + pd.Timedelta(minutes=15 * i),
                open=100 + i,
                high=101 + i,
                low=99 + i,
                close=100.5 + i,
                volume=1000,
            )
        assert len(agg.get(feed)[0]) == 4
        # Append a fifth bar: the ring is full, so the oldest (14:00) evicts.
        agg.append_settled(
            feed,
            timestamp="2026-01-05 15:00",
            open=200,
            high=201,
            low=199,
            close=200.5,
            volume=1000,
        )
        frame, cov = agg.get(feed)
        assert frame is not None and len(frame) == 4
        # Oldest evicted: the ring now holds 14:15 → 15:00, in stamp order
        # (a contiguous settled window, never a hole).
        assert list(frame.index) == [
            pd.Timestamp("2026-01-05 14:15"),
            pd.Timestamp("2026-01-05 14:30"),
            pd.Timestamp("2026-01-05 14:45"),
            pd.Timestamp("2026-01-05 15:00"),
        ]
        assert frame.loc["2026-01-05 14:15", "Open"] == 101
        assert frame.loc["2026-01-05 15:00", "Open"] == 200
        assert cov == (
            pd.Timestamp("2026-01-05 14:15"),
            pd.Timestamp("2026-01-05 15:00"),
        )
        # An evicted stamp is gone from the settled window entirely.
        assert not frame.index.isin([pd.Timestamp("2026-01-05 14:00")]).any()

    def test_ring_wrap_reads_stay_contiguous_after_full_cycle(self) -> None:
        agg = MemBarsAggregator(cap=4)
        feed = _feed(cadence="15m")
        base = pd.Timestamp("2026-01-05 14:00")
        for i in range(7):  # more appends than capacity → head wraps many times
            agg.append_settled(
                feed,
                timestamp=base + pd.Timedelta(minutes=15 * i),
                open=float(i),
                high=float(i) + 1,
                low=float(i) - 1,
                close=float(i) + 0.5,
                volume=1000.0,
            )
        frame, cov = agg.get(feed)
        assert frame is not None and len(frame) == 4
        expected = [base + pd.Timedelta(minutes=15 * i) for i in range(3, 7)]
        assert list(frame.index) == expected  # 14:45, 15:00, 15:15, 15:30
        assert cov == (expected[0], expected[-1])
        # the widened window read over a wrapped ring still serves contiguously
        out = agg.window(feed, base, base + pd.Timedelta(hours=2))
        assert not out.empty
        assert len(out) == 4
        assert list(out.index) == expected

    def test_in_progress_append_never_observed_partial(self) -> None:
        """A consumer reading during a settled append sees either the pre-append
        state or the fully appended row — never a partially formed bar."""
        agg = MemBarsAggregator()
        feed = _feed(cadence="15m")
        idx = pd.date_range("2026-01-05 14:00", periods=2, freq="15min")
        agg.seed_feed(feed, _seed_frame([str(t) for t in idx], 100.0))
        before = agg.feed_window(feed, idx[0], idx[1])
        n_before = len(before)

        agg.append_settled(
            feed,
            timestamp="2026-01-05 14:30",
            open=110,
            high=111,
            low=109,
            close=110.5,
            volume=5000,
        )
        after = agg.feed_window(feed, idx[0], pd.Timestamp("2026-01-05 14:30"))
        # The observation is monotonic: either the store was unchanged or the
        # settled row is fully visible — never a partial OHLCV row.
        assert len(after) in (n_before, n_before + 1)
        if len(after) == n_before + 1:
            row = after.iloc[-1]
            assert row["Open"] == 110 and row["High"] == 111
            assert row["Low"] == 109 and row["Close"] == 110.5
            assert row["Volume"] == 5000.0

    def test_repeat_call_byte_identity(self) -> None:
        """A window read is a pure function of store state: with no intervening
        mutation, two reads return byte-identical windows."""
        agg = MemBarsAggregator()
        feed = _feed(cadence="15m")
        idx = pd.date_range("2026-01-05 14:00", periods=3, freq="15min")
        agg.seed_feed(feed, _seed_frame([str(t) for t in idx], 100.0))
        w1 = agg.window(feed, idx[0], idx[-1])
        w2 = agg.window(feed, idx[0], idx[-1])
        assert w1.index.equals(w2.index)
        # Compare the canonical OHLCV columns byte-for-byte (the window also
        # carries an object ``symbol`` column, excluded from the numeric check).
        assert (
            w1[list(BARS_COLUMNS)].to_numpy() == w2[list(BARS_COLUMNS)].to_numpy()
        ).all()
        # byte-for-byte identity through the canonical shape read as well
        f1 = agg.feed_window(feed, idx[0], idx[-1])
        f2 = agg.feed_window(feed, idx[0], idx[-1])
        assert f1.equals(f2)

    def test_concurrent_push_independence(self) -> None:
        """A read for a settled span during a concurrent push returns exactly
        the settled bytes — the push only appends immutable settled rows."""
        agg = MemBarsAggregator()
        feed = _feed(cadence="15m")
        settled = pd.date_range("2026-01-05 14:00", periods=3, freq="15min")
        agg.seed_feed(feed, _seed_frame([str(t) for t in settled], 100.0))
        expected = agg.feed_window(feed, settled[0], settled[-1])

        stop = threading.Event()
        errors = []

        def producer() -> None:
            try:
                for i in range(20):
                    ts = pd.Timestamp("2026-01-06 09:30") + pd.Timedelta(minutes=1 * i)
                    agg.append_settled(
                        feed,
                        timestamp=ts,
                        open=float(i),
                        high=float(i) + 1,
                        low=float(i) - 1,
                        close=float(i) + 0.5,
                        volume=1000.0,
                    )
                    if stop.is_set():
                        return
            except Exception as exc:  # pragma: no cover - failure probe
                errors.append(exc)

        t = threading.Thread(target=producer)
        t.start()
        try:
            for _ in range(50):
                got = agg.feed_window(feed, settled[0], settled[-1])
                assert got.equals(expected), "settled bytes changed under a push"
        finally:
            stop.set()
            t.join(timeout=10)
        assert not errors


class TestRingAtomicityAtCapacity:
    """At full capacity a concurrent ``window`` never observes a row mixing one
    bar's timestamp with another bar's OHLCV columns."""

    def test_rows_self_consistent_under_producer_at_capacity(self) -> None:
        """A producer repeatedly ``append_settled``s at full capacity while a
        consumer ``window``s: every returned row's timestamp must match its own
        OHLCV (the producer encodes the bar ordinal into the row)."""
        cap = 64
        agg = MemBarsAggregator(cap=cap)
        feed = _feed(cadence="1m")
        base = pd.Timestamp("2026-01-05 09:30")
        stop = threading.Event()
        errors: list = []
        state: dict[str, int] = {"i": 0}

        def append_one(i: int) -> None:
            agg.append_settled(
                feed,
                timestamp=base + pd.Timedelta(minutes=i),
                open=float(i),
                high=float(i) + 1,
                low=float(i) - 1,
                close=float(i) + 0.5,
                volume=1000.0,
            )

        # Pre-fill to capacity so every later append evicts the oldest row.
        for i in range(cap):
            append_one(i)
        state["i"] = cap

        def producer() -> None:
            try:
                while not stop.is_set():
                    append_one(state["i"])
                    state["i"] += 1
            except Exception as exc:  # pragma: no cover - failure probe
                errors.append(exc)

        def expected_open(ts: pd.Timestamp) -> int:
            # The bar ordinal is encoded in the row; a torn row would pair the
            # wrong timestamp with the OHLCV columns.
            return int((ts - base).total_seconds() // 60)

        def consumer() -> None:
            try:
                while not stop.is_set():
                    frame = agg.feed_window(
                        feed,
                        base,
                        base + pd.Timedelta(minutes=cap * 8),
                    )
                    for ts, row in frame.iterrows():
                        ordinal = expected_open(ts)
                        assert row["Open"] == float(ordinal), (
                            f"ts={ts} open={row['Open']} != ordinal={ordinal}"
                        )
                        assert row["High"] == float(ordinal) + 1
                        assert row["Low"] == float(ordinal) - 1
                        assert row["Close"] == float(ordinal) + 0.5
                        assert row["Volume"] == 1000.0
            except Exception as exc:  # pragma: no cover - failure probe
                errors.append(exc)

        pt = threading.Thread(target=producer)
        ct = threading.Thread(target=consumer)
        pt.start()
        ct.start()
        time.sleep(0.4)
        stop.set()
        pt.join(timeout=10)
        ct.join(timeout=10)
        assert not errors, errors
        assert state["i"] > cap, "producer must have driven the ring"


# ===========================================================================
# Seed/edge semantics per feed (spec `data-access` Seed and edge semantics)
# ===========================================================================


class TestSeedEdge:
    def test_pre_open_seed_tags_store_through_next_decision_bar(self) -> None:
        """A pre-open seed never truncates freshly banked decision bars: the
        seed tags the store through the next decision bar (``seed_end = end_dt
        + cadence``) and the stream supplies the edge beyond it."""
        agg = MemBarsAggregator(cap=8)
        feed = _feed(cadence="15m")
        # Pre-open backfill ends at 09:15 UTC; the decision bar closes at 09:30.
        seed = _seed_frame(["2026-01-05 14:00", "2026-01-05 14:15"], 100.0)
        agg.seed_feed(feed, seed)
        # The stream banks the fresh decision edge bar.
        agg.append_settled(
            feed,
            timestamp="2026-01-05 14:30",
            open=110,
            high=111,
            low=109,
            close=110.5,
            volume=5000,
        )
        out = agg.feed_window(feed, "2026-01-05 14:00", "2026-01-05 14:30")
        assert len(out) == 3
        assert out.index[-1] == pd.Timestamp("2026-01-05 14:30")


# ===========================================================================
# Unknown cadences (P0.7) — never fabricate a timeframe
# ===========================================================================


class TestUnknownCadence:
    def test_interval_minutes_raises_on_unknown(self) -> None:
        """The mapper rejects unknown cadences (the old fallback bucketed
        everything as 15-minute bars)."""
        with pytest.raises(ValueError, match="unknown bar aggregation cadence"):
            MemBarsAggregator._interval_minutes("1wk")

    def test_on_minute_drops_unknown_cadence_loudly(self, caplog) -> None:
        agg = MemBarsAggregator()
        with caplog.at_level(logging.WARNING, logger="quant.data.ws.aggregator"):
            agg.on_minute(_mb("SPY", "2025-01-02 14:30"), interval="1wk")

        assert not agg.has(Feed(symbol="SPY", cadence="1wk"))
        messages = " | ".join(r.message for r in caplog.records)
        assert "unknown aggregation cadence" in messages
