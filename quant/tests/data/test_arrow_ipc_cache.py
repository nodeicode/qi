"""Direct tests for the generic Arrow IPC data plane and SQLite catalog."""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pyarrow as pa

from quant.data.cache.arrow_ipc import ArrowIpcCache, CacheKey, SimpleDatasetSpec


def _key(symbol: str = "SPY") -> CacheKey:
    return CacheKey.build("bars", "alpaca", "stock", {"symbol": symbol}, "1m")


def _table(start: str = "2025-01-02 14:30", periods: int = 3) -> pa.Table:
    timestamps = pd.date_range(start, periods=periods, freq="min", tz="UTC")
    return pa.table(
        {"timestamp": timestamps, "close": [float(index) for index in range(periods)]}
    )


def test_roundtrip_and_exact_coverage(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=2)
    cache.commit_timeseries(_key(), spec, _table(), [(start, end)])

    result = cache.read_range(_key(), spec, start, end)
    assert result is not None
    assert result.covered is True
    assert result.table.num_rows == 3
    assert cache.missing_ranges(_key(), start, end) == []
    assert cache.missing_ranges(_key(), start - timedelta(minutes=1), end)


def test_later_generation_replaces_partition_and_deduplicates(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    first = _table(periods=2)
    second = pa.table(
        {
            "timestamp": pd.date_range(
                "2025-01-02 14:31", periods=2, freq="min", tz="UTC"
            ),
            "close": [99.0, 2.0],
        }
    )
    cache.commit_timeseries(
        _key(), spec, first, [(start, start + timedelta(minutes=1))]
    )
    cache.commit_timeseries(
        _key(),
        spec,
        second,
        [(start + timedelta(minutes=1), start + timedelta(minutes=2))],
    )

    result = cache.read_range(_key(), spec, start, start + timedelta(minutes=2))
    assert result is not None
    frame = result.table.to_pandas()
    assert len(frame) == 3
    assert (
        frame.loc[
            frame["timestamp"] == pd.Timestamp("2025-01-02 14:31", tz="UTC"), "close"
        ].item()
        == 99.0
    )


def test_empty_coverage_suppresses_refetch_without_creating_data_file(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, tzinfo=UTC)
    end = start + timedelta(days=1)
    cache.commit_timeseries(_key(), spec, None, [(start, end)])

    result = cache.read_range(_key(), spec, start, end)
    assert result is not None and result.covered
    assert result.table.num_rows == 0
    assert cache.stats()["entries"] == 0


def test_validation_deactivates_corrupted_active_file(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    cache.commit_timeseries(
        _key(), spec, _table(), [(start, start + timedelta(minutes=2))]
    )
    path = next(cache.data_dir.rglob("*.arrow"))
    path.write_bytes(b"broken")

    assert str(path) in cache.validate()
    res = cache.read_range(_key(), spec, start, start + timedelta(minutes=2))
    assert res is not None
    assert res.table.num_rows == 0
    # A deactivated partition with data-outcome coverage is a miss, never an
    # empty result marked covered (callers must fetch, not serve loss).
    assert res.covered is False


def test_outcome_aware_coverage(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, tzinfo=UTC)
    end = start + timedelta(days=1)
    cache.commit_timeseries(_key(), spec, None, [(start, end)])

    assert cache.is_covered(_key(), start, end) is True
    assert cache.is_covered(_key(), start, end, outcomes=("data",)) is False
    assert cache.is_covered(_key(), start, end, outcomes=("empty",)) is True
    assert cache.missing_ranges(_key(), start, end, outcomes=("data",)) != []
    assert cache.missing_ranges(_key(), start, end, outcomes=("empty",)) == []


def test_recommit_covered_window_writes_nothing(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=2)
    cache.commit_timeseries(_key(), spec, _table(), [(start, end)])
    files_before = set(cache.data_dir.rglob("*.arrow"))
    rows_before = cache.stats()["rows"]

    cache.commit_timeseries(_key(), spec, _table(), [(start, end)])

    assert set(cache.data_dir.rglob("*.arrow")) == files_before
    assert cache.stats()["rows"] == rows_before
    assert cache.stats()["entries"] == 1


def test_covered_but_missing_partition_rewrites(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=2)
    cache.commit_timeseries(_key(), spec, _table(), [(start, end)])
    for path in cache.data_dir.rglob("*.arrow"):
        path.unlink()

    cache.commit_timeseries(_key(), spec, _table(), [(start, end)])

    result = cache.read_range(_key(), spec, start, end)
    assert result is not None and result.table.num_rows == 3


def test_grow_partial_day_and_reclaim_superseded(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    day = datetime(2025, 1, 2, tzinfo=UTC)
    first = pa.table(
        {
            "timestamp": pd.date_range(
                "2025-01-02 14:30", periods=2, freq="min", tz="UTC"
            ),
            "close": [1.0, 2.0],
        }
    )
    second = pa.table(
        {
            "timestamp": pd.date_range(
                "2025-01-02 14:32", periods=2, freq="min", tz="UTC"
            ),
            "close": [3.0, 4.0],
        }
    )
    cache.commit_timeseries(
        _key(),
        spec,
        first,
        [
            (
                day + timedelta(hours=14, minutes=30),
                day + timedelta(hours=14, minutes=31),
            )
        ],
    )
    cache.commit_timeseries(
        _key(),
        spec,
        second,
        [
            (
                day + timedelta(hours=14, minutes=32),
                day + timedelta(hours=14, minutes=33),
            )
        ],
    )

    result = cache.read_range(
        _key(), spec, day + timedelta(hours=14), day + timedelta(hours=15)
    )
    assert result is not None and result.table.num_rows == 4
    # one active partition remains; the superseded generation was unlinked and
    # its inactive catalog row pruned, so no dead record accumulates
    assert len(list(cache.data_dir.rglob("*.arrow"))) == 1
    with cache._connect() as conn:
        row_count = conn.execute("SELECT COUNT(*) FROM data_files").fetchone()[0]
    assert row_count == 1


def test_reclaim_inactive_files_removes_only_stale(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=2)
    cache.commit_timeseries(_key(), spec, _table(), [(start, end)])
    files = list(cache.data_dir.rglob("*.arrow"))
    assert len(files) == 1
    stale = files[0]
    old = time.time() - (48 * 3600)
    os.utime(stale, (old, old))
    with cache._lock, cache._connect() as conn:
        conn.execute("UPDATE data_files SET active=0")
        conn.commit()

    assert cache.reclaim_inactive_files(older_than=24 * 3600) == 1
    assert not stale.exists()
    assert cache.stats()["entries"] == 0


def test_write_verify_toggle_enables_read_back(tmp_path, monkeypatch) -> None:
    monkeypatch.setenv("QI_CACHE_VERIFY_WRITE", "1")
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    cache.commit_timeseries(
        _key(), spec, _table(), [(start, start + timedelta(minutes=2))]
    )
    result = cache.read_range(_key(), spec, start, start + timedelta(minutes=2))
    assert result is not None and result.table.num_rows == 3


def test_zstd_compression_shrinks_and_reads_byte_identical(tmp_path) -> None:
    import numpy as np

    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    n = 23_400
    rng = np.random.default_rng(7)
    mid = np.round(
        100.0 + np.cumsum(rng.choice([0, 0, 0, 0, 0.01, -0.01, 0.02], size=n)), 2
    )
    ts = pd.date_range("2025-03-13 13:30:01", periods=n, freq="s", tz="UTC")
    table = pa.table({"timestamp": ts, "mid": mid})
    start = pd.Timestamp("2025-03-13 13:30:01", tz="UTC")
    end = start + pd.Timedelta(seconds=n - 1)
    cache.commit_timeseries(_key("Z1"), spec, table, [(start, end)])

    files = list(cache.data_dir.rglob("*.arrow"))
    assert len(files) == 1
    # zstd-3 output is well under the uncompressed float64 footprint (2 cols * 8B/row).
    assert files[0].stat().st_size < (n * 16) // 3

    result = cache.read_range(_key("Z1"), spec, start, end)
    assert result is not None and result.table.num_rows == n
    got = result.table.to_pandas().sort_values("timestamp").reset_index(drop=True)
    assert (got["mid"].to_numpy() == mid).all()


def test_mixed_codec_partitions_read_back_identically(tmp_path) -> None:
    from datetime import UTC, datetime

    import pyarrow.ipc as ipc

    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    key_a, key_b = _key("MA"), _key("MB")
    table = pa.table(
        {
            "timestamp": pd.date_range(
                "2025-01-02 14:30", periods=3, freq="min", tz="UTC"
            ),
            "close": [1.0, 2.0, 3.0],
        }
    )
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=2)
    cache.commit_timeseries(key_a, spec, table, [(start, end)])

    # Write key B as an uncompressed IPC partition at the primitive's expected
    # path + catalog row, simulating an older uncompressed generation that a
    # mixed-rollout catalog must still read.
    with cache._lock, cache._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        key_b_id = cache._key_id(conn, key_b)
        date = "2025-01-02"
        path = cache._partition_path(key_b, date, "uncompressed")
        path.parent.mkdir(parents=True, exist_ok=True)
        normal = cache._normalise_table(table, spec)
        with (
            pa.OSFile(str(path), "wb") as sink,
            ipc.new_file(sink, normal.schema) as writer,
        ):
            writer.write_table(normal)
        ts = pd.to_datetime(cache._table_to_frame(normal)["timestamp"], utc=True)
        conn.execute(
            """INSERT INTO data_files(key_id, partition_date, generation, path, min_ts_ns, max_ts_ns,
               rows, bytes, checksum, schema_fingerprint, active, committed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
            (
                key_b_id,
                date,
                "uncompressed",
                str(path.relative_to(cache.root)),
                int(ts.min().value),
                int(ts.max().value),
                normal.num_rows,
                path.stat().st_size,
                cache._checksum(path),
                cache._schema_fingerprint(normal),
                datetime.now(UTC).isoformat(),
            ),
        )
        conn.commit()

    ra = cache.read_range(key_a, spec, start, end)
    rb = cache.read_range(key_b, spec, start, end)
    assert ra is not None and rb is not None
    assert ra.table.to_pandas().equals(rb.table.to_pandas())
    assert cache.stats()["entries"] == 2


def test_cleanup_temporary_files_is_age_aware(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    fresh = cache.root / "fresh.tmp"
    stale = cache.root / "stale.tmp"
    fresh.write_bytes(b"x")
    stale.write_bytes(b"x")
    old = time.time() - (2 * 3600)
    os.utime(stale, (old, old))

    cache.cleanup_temporary_files()

    assert fresh.exists()  # recent in-flight tmp survives cleanup
    assert not stale.exists()  # stale tmp is reclaimed


def test_concurrent_readers_observe_only_committed_data(tmp_path) -> None:
    import threading

    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, tzinfo=UTC)
    stop = threading.Event()
    errors: list[str] = []

    def writer() -> None:
        for i in range(40):
            # Non-overlapping 2-second windows: each commit adds exactly 2 new
            # rows and supersedes the prior day partition, so the day grows by
            # 2 per commit and every publication unlinks an old generation.
            t0 = start + timedelta(seconds=2 * i)
            t1 = start + timedelta(seconds=2 * i + 1)
            table = pa.table(
                {
                    "timestamp": pd.date_range(t0, periods=2, freq="s", tz="UTC"),
                    "close": [float(i), float(i)],
                }
            )
            cache.commit_timeseries(_key("C1"), spec, table, [(t0, t1)])
        stop.set()

    def reader() -> None:
        while not stop.is_set():
            try:
                res = cache.read_range(
                    _key("C1"), spec, start, start + timedelta(minutes=5)
                )
                # None (key not yet created) or an empty read (no file published
                # yet) before the first commit lands are legitimately skipped.
                if res is None or res.table.num_rows == 0:
                    continue
                rows = res.table.to_pandas()["timestamp"].tolist()
                # Each commit appends exactly 2 rows at a fresh head, so any
                # consistent snapshot is a strictly increasing, even-length
                # prefix; a torn/partial publication would break that.
                if rows != sorted(rows) or len(rows) % 2 != 0:
                    errors.append(f"inconsistent read of {len(rows)} rows")
            except Exception as exc:  # pragma: no cover - failure surface
                errors.append(str(exc))

    threads = [threading.Thread(target=reader) for _ in range(4)]
    for t in threads:
        t.start()
    writer()
    for t in threads:
        t.join(timeout=30)

    assert errors == []
    final = cache.read_range(_key("C1"), spec, start, start + timedelta(minutes=5))
    assert final is not None and final.table.num_rows == 80
    assert cache.stats()["entries"] == 1  # serialized: one active generation holds all


def test_outcome_filter_accepts_one_shot_iterables(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, tzinfo=UTC)
    end = start + timedelta(days=1)
    cache.commit_timeseries(_key("G1"), spec, None, [(start, end)])

    # A generator is a one-shot iterable: probing for "data" must not exhaust
    # the stream before the "empty" probe.
    assert cache.is_covered(_key("G1"), start, end, outcomes=iter(("empty",))) is True
    assert cache.is_covered(_key("G1"), start, end, outcomes=iter(("data",))) is False


def test_disjoint_point_ranges_recommit_writes_nothing(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    day = datetime(2025, 1, 2, tzinfo=UTC)
    t30 = day + timedelta(hours=14, minutes=30)
    t32 = day + timedelta(hours=14, minutes=32)
    table = pa.table(
        {"timestamp": pd.to_datetime([t30, t32], utc=True), "close": [1.0, 2.0]}
    )
    ranges = [(t30, t30), (t32, t32)]
    cache.commit_timeseries(_key("P1"), spec, table, ranges)
    files_before = set(cache.data_dir.rglob("*.arrow"))

    cache.commit_timeseries(_key("P1"), spec, table, ranges)

    assert set(cache.data_dir.rglob("*.arrow")) == files_before
    assert cache.stats()["entries"] == 1


def test_read_missing_partition_is_not_covered(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=2)
    cache.commit_timeseries(_key("M1"), spec, _table(), [(start, end)])
    for path in cache.data_dir.rglob("*.arrow"):
        path.unlink()

    res = cache.read_range(_key("M1"), spec, start, end)
    assert res is not None
    assert res.table.num_rows == 0
    assert res.covered is False  # never a silent empty read marked covered


def test_reclaim_prunes_rows_with_missing_files(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    cache.commit_timeseries(
        _key("R1"), spec, _table(), [(start, start + timedelta(minutes=2))]
    )
    with cache._lock, cache._connect() as conn:
        conn.execute("UPDATE data_files SET active=0")
        conn.commit()
    for path in cache.data_dir.rglob("*.arrow"):
        path.unlink()

    # Fresh (not age-stale) but with the file confirmed absent: the row must
    # still be pruned, and nothing counts as an unlink of a missing file.
    assert cache.reclaim_inactive_files(older_than=24 * 3600) == 0
    with cache._connect() as conn:
        row_count = conn.execute("SELECT COUNT(*) FROM data_files").fetchone()[0]
    assert row_count == 0


def test_commit_with_empty_ranges_still_appends_rows(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    cache.commit_timeseries(
        _key("E1"), spec, _table(), [(start, start + timedelta(minutes=2))]
    )
    # No declared covered ranges: nothing is claimed as covered, so the new row
    # must be merged and stored, not silently skipped as "already there".
    more = pa.table(
        {
            "timestamp": pd.to_datetime(["2025-01-02 15:00"], utc=True),
            "close": [9.0],
        }
    )
    cache.commit_timeseries(_key("E1"), spec, more, [])

    res = cache.read_range(
        _key("E1"),
        spec,
        datetime(2025, 1, 2, 14, 0, tzinfo=UTC),
        datetime(2025, 1, 2, 16, 0, tzinfo=UTC),
    )
    assert res is not None and res.table.num_rows == 4


def test_partial_rebuild_does_not_authorize_skip_of_lost_rows(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    day = datetime(2025, 1, 2, tzinfo=UTC)
    t30 = day + timedelta(hours=14, minutes=30)
    t32 = day + timedelta(hours=14, minutes=32)

    def table_for(stamp, close):
        return pa.table(
            {"timestamp": pd.to_datetime([stamp], utc=True), "close": [close]}
        )

    # 1. commit window A
    cache.commit_timeseries(_key("RB"), spec, table_for(t30, 1.0), [(t30, t30)])
    # 2. lose the day partition file
    for p in cache.data_dir.rglob("*.arrow"):
        p.unlink()
    # 3. commit disjoint window B, which rebuilds the day with only B's rows
    cache.commit_timeseries(_key("RB"), spec, table_for(t32, 2.0), [(t32, t32)])
    # 4. recommit A: A's data coverage was withdrawn on rebuild, so this must
    #    rewrite and restore the row, not skip it as covered-but-absent
    cache.commit_timeseries(_key("RB"), spec, table_for(t30, 1.0), [(t30, t30)])

    res = cache.read_range(_key("RB"), spec, day, day + timedelta(hours=23))
    assert res is not None
    ts = res.table.to_pandas()["timestamp"]
    assert sorted(ts.dt.strftime("%H:%M").tolist()) == ["14:30", "14:32"]


def test_stock_cache_key_includes_provider(tmp_path) -> None:
    from quant.data.cache.stock import StockDataCache

    alpaca_cache = StockDataCache(str(tmp_path / "a"), provider="alpaca")
    databento_cache = StockDataCache(str(tmp_path / "d"), provider="databento")

    assert alpaca_cache._key("SPY", "1m") != databento_cache._key("SPY", "1m")
    assert (
        alpaca_cache._key("SPY", "1m").digest
        != databento_cache._key("SPY", "1m").digest
    )


def test_rebuild_keeps_neighbor_day_coverage(tmp_path) -> None:
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    key = _key("MD")
    ts = pd.to_datetime(
        ["2025-01-01 14:30", "2025-01-02 14:30", "2025-01-03 14:30"], utc=True
    )
    table = pa.table({"timestamp": ts, "close": [1.0, 2.0, 3.0]})
    start = datetime(2025, 1, 1, 14, 30, tzinfo=UTC)
    end = datetime(2025, 1, 3, 14, 30, tzinfo=UTC)
    # One multi-day fetch records a single coverage segment spanning 3 days.
    cache.commit_timeseries(key, spec, table, [(start, end)])

    # Lose day-2's partition file.
    day2 = cache.data_dir / key.digest / "date=2025-01-02"
    for p in day2.glob("*.arrow"):
        p.unlink()
    # Rebuild day-2 from a narrower window: only the lost day's portion of the
    # segment may be withdrawn — day-1 and day-3 keep their coverage.
    t2 = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    table2 = pa.table(
        {"timestamp": pd.to_datetime(["2025-01-02 14:30"], utc=True), "close": [2.0]}
    )
    cache.commit_timeseries(key, spec, table2, [(t2, t2)])

    assert (
        cache.is_covered(
            key, start, datetime(2025, 1, 1, 14, 30, tzinfo=UTC), outcomes=("data",)
        )
        is True
    )
    assert (
        cache.is_covered(
            key, end, datetime(2025, 1, 3, 14, 30, tzinfo=UTC), outcomes=("data",)
        )
        is True
    )
    res = cache.read_range(key, spec, datetime(2025, 1, 1, 0, 0, tzinfo=UTC), end)
    assert res is not None and res.table.num_rows == 3


def test_property_committed_rows_never_silently_dropped(tmp_path) -> None:
    """Model-based property: across random commit/lose/rebuild sequences, any
    day that still has a partition serves every row committed for it since the
    day's last loss. Guards the skip logic against authorizing rows the
    partition no longer contains (empty ranges, disjoint ranges, stale
    coverage after a rebuild)."""
    import numpy as np

    rng = np.random.default_rng(42)
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    key = _key("PR")
    days = [datetime(2025, 1, 5, tzinfo=UTC) + timedelta(days=1) * i for i in range(3)]
    stamps = sorted(
        day + timedelta(hours=9, minutes=m) for day in days for m in (0, 30)
    )
    expected: dict[str, set[pd.Timestamp]] = {}

    def stamps_for(date_str: str) -> set[pd.Timestamp]:
        return expected.setdefault(date_str, set())

    for step in range(80):
        # 1. Randomly lose a day's partition file (deletion / validation loss).
        if rng.random() < 0.2:
            present_days = {
                p.parent.name
                for p in cache.data_dir.rglob("*.arrow")
                if p.parent.name.startswith("date=")
            }
            if present_days:
                victim = present_days.pop()
                for p in (cache.data_dir / key.digest / victim).glob("*.arrow"):
                    p.unlink()
                expected[victim[5:]] = set()  # rows gone until recommitted

        # 2. Commit a small random window: point ranges, one span, or none.
        picks = sorted(rng.choice(stamps, size=int(rng.integers(1, 4)), replace=False))
        table = pa.table(
            {
                "timestamp": pd.to_datetime(picks, utc=True),
                "close": [float(i) for i in range(len(picks))],
            }
        )
        roll = rng.random()
        if roll < 0.2:
            ranges = []
        elif roll < 0.6:
            ranges = [(t, t) for t in picks]
        else:
            ranges = [(min(picks), max(picks))]
        cache.commit_timeseries(key, spec, table, ranges)
        for t in picks:
            stamps_for(t.strftime("%Y-%m-%d")).add(t)

        # 3. Any day with a partition must serve all its expected rows.
        for date_str, marked in expected.items():
            day_dir = cache.data_dir / key.digest / f"date={date_str}"
            if not any(day_dir.glob("*.arrow")):
                continue
            day_start = pd.Timestamp(date_str, tz="UTC")
            res = cache.read_range(
                key,
                spec,
                day_start,
                day_start + pd.Timedelta(days=1) - pd.Timedelta(nanoseconds=1),
            )
            assert res is not None
            got = set(res.table.to_pandas()["timestamp"])
            missing = marked - got
            assert not missing, (
                f"step {step}: rows {sorted(t.isoformat() for t in missing)} "
                f"missing from covered read"
            )
            # Nothing extra either: a partition must contain exactly the rows
            # committed for it since its last loss (no leaked neighbor rows).
            stray = got - marked
            assert not stray, (
                f"step {step}: unexpected rows {sorted(t.isoformat() for t in stray)}"
            )


def test_content_digest_and_commit_distinguish_dictionary_values(tmp_path) -> None:
    """Dictionary-encoded columns with identical codes but different values
    must not collide on the digest, or a real data update would be skipped."""
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)

    def table_for(values):
        return pa.table(
            {
                "timestamp": pd.date_range(
                    "2025-01-02 14:30", periods=3, freq="min", tz="UTC"
                ),
                "kind": pa.array(values, type=pa.dictionary(pa.int8(), pa.string())),
            }
        )

    first = table_for(["a", "a", "b"])
    second = table_for(["x", "x", "y"])
    assert cache._content_digest(first) != cache._content_digest(second)

    cache.commit_timeseries(
        _key("D1"), spec, first, [(start, start + timedelta(minutes=2))]
    )
    cache.commit_timeseries(
        _key("D1"), spec, second, [(start, start + timedelta(minutes=2))]
    )
    res = cache.read_range(_key("D1"), spec, start, start + timedelta(minutes=2))
    assert res is not None
    assert res.table.to_pandas()["kind"].tolist() == ["x", "x", "y"]


def test_concurrent_constructors_migrate_legacy_catalog_once(tmp_path) -> None:
    """Two constructors opening the same legacy catalog (no content_digest) must
    serialize the schema migration instead of racing into a duplicate column."""
    import sqlite3 as raw_sqlite3
    from concurrent.futures import ThreadPoolExecutor

    root = tmp_path / "arrow_ipc_v1"
    root.mkdir(parents=True)
    with raw_sqlite3.connect(root / "catalog.sqlite") as conn:
        conn.executescript(
            """
            CREATE TABLE cache_keys(id INTEGER PRIMARY KEY, key_hash TEXT UNIQUE,
                canonical_key TEXT UNIQUE, dataset TEXT, schema_version INTEGER,
                created_at TEXT);
            CREATE TABLE data_files(id INTEGER PRIMARY KEY, key_id INTEGER,
                partition_date TEXT, generation TEXT, path TEXT, min_ts_ns INTEGER,
                max_ts_ns INTEGER, rows INTEGER, bytes INTEGER, checksum TEXT,
                schema_fingerprint TEXT, active INTEGER DEFAULT 1, committed_at TEXT);
            CREATE TABLE schema_migrations(version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL);
            CREATE TABLE coverage_segments(id INTEGER PRIMARY KEY, key_id INTEGER,
                start_ns INTEGER, end_ns INTEGER, fresh_until_ns INTEGER, outcome TEXT);
            CREATE TABLE reference_files(id INTEGER PRIMARY KEY, key_id INTEGER,
                path TEXT, checksum TEXT, schema_fingerprint TEXT, fresh_until_ns INTEGER,
                active INTEGER DEFAULT 1, committed_at TEXT);
            """
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        caches = list(pool.map(lambda _: ArrowIpcCache(tmp_path), range(4)))
    assert len(caches) == 4
    with caches[0]._connect() as conn:
        columns = [row["name"] for row in conn.execute("PRAGMA table_info(data_files)")]
    assert "content_digest" in columns


def test_stock_get_missing_partition_propagates_miss(tmp_path) -> None:
    """A read that cannot materialize covered rows must surface as a miss
    (None) through the facade, never an empty frame a consumer serves as a
    cache hit; a legitimately empty-covered window stays an empty frame."""
    from quant.data.cache.stock import StockDataCache

    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=2)

    cache = StockDataCache(str(tmp_path))
    frame = pd.DataFrame(
        {"close": [1.0, 2.0, 3.0]},
        index=pd.date_range("2025-01-02 14:30", periods=3, freq="min", tz="UTC"),
    )
    cache.put("SPY", start, end, "1m", frame)
    for p in cache._engine.data_dir.rglob("*.arrow"):
        p.unlink()
    assert cache.get("SPY", start, end, "1m") is None  # raced/missing => miss

    empty_cache = StockDataCache(str(tmp_path / "empty"))
    empty_cache.update_coverage("SPY", "1m", start, end)  # empty outcome
    df = empty_cache.get("SPY", start, end, "1m")
    assert df is not None and df.empty  # empty-covered is a legit empty, not a miss


def test_read_window_returns_the_decoded_table(tmp_path) -> None:
    """A read hands back the decoded Arrow table, not a pandas round trip.

    The read path normalizes nothing it did not write: ``_normalise_table``
    already sorted and de-duplicated at commit, so the rows come back in write
    order with the window applied. ``covered`` still reports the coverage claim.
    """
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=2)
    cache.commit_timeseries(_key(), spec, _table(), [(start, end)])

    result = cache.read_range(_key(), spec, start, end)
    assert result is not None
    assert isinstance(result.table, pa.Table)
    assert result.covered is True
    assert result.table.column_names == ["timestamp", "close"]
    stamps = result.table.column("timestamp").cast(pa.timestamp("ns", tz="UTC"))
    values = stamps.to_pylist()
    assert values == sorted(values)
    assert len(values) == len(set(values))


def test_read_window_excludes_rows_outside_the_bounds(tmp_path) -> None:
    """The window is closed on both ends and cuts exactly the rows outside it."""
    cache = ArrowIpcCache(tmp_path)
    spec = SimpleDatasetSpec("bars")
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=4)
    cache.commit_timeseries(_key(), spec, _table(periods=5), [(start, end)])

    middle = cache.read_range(
        _key(), spec, start + timedelta(minutes=1), end - timedelta(minutes=1)
    )
    assert middle is not None
    assert middle.table.num_rows == 3
    assert middle.table.column("close").to_pylist() == [1.0, 2.0, 3.0]

    outside = cache.read_range(
        _key(), spec, end + timedelta(minutes=10), end + timedelta(minutes=20)
    )
    assert outside is not None
    assert outside.table.num_rows == 0


def test_read_with_a_broader_row_identity_still_windows(tmp_path) -> None:
    """A spec whose identity spans more than its timestamp keeps the normalize.

    Such a series cannot rely on the write path making the timestamp globally
    unique, so it takes the normalizing read instead of the Arrow fast path —
    same rows in, same rows out.
    """
    cache = ArrowIpcCache(tmp_path)
    fast_spec = SimpleDatasetSpec("bars")
    wide_spec = SimpleDatasetSpec("bars", identity_columns=("timestamp", "close"))
    start = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)
    end = start + timedelta(minutes=2)
    table = _table()
    cache.commit_timeseries(_key(), fast_spec, table, [(start, end)])

    fast = cache.read_range(_key(), fast_spec, start, end)
    wide = cache.read_range(_key(), wide_spec, start, end)
    assert fast is not None and wide is not None
    assert wide.table.num_rows == fast.table.num_rows == 3
    assert (
        wide.table.column("close").to_pylist() == fast.table.column("close").to_pylist()
    )
