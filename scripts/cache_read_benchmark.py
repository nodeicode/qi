"""Read-path benchmark for the data cache (benchmark-gated D7 evidence).

Shapes a small 1-second quote cache and replays two warm-read workloads to
answer the D7 question: is IPC-zstd adequate at scale, or does a
sparse-lookup workload justify Parquet (row-group + column pruning)? It
reports the read profile (distinct partitions, parses per partition, parse
volume, wall time) and a direct IPC-zstd vs Parquet-zstd sparse-lookup
comparison. Numbers are machine-specific; the decision rule is recorded in
the `data-cache-hardening` design Appendix's Benchmark record.

Run:  uv run python scripts/cache_read_benchmark.py
"""

from __future__ import annotations

import os
import time
import tempfile
from datetime import UTC, datetime

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.ipc as ipc
import pyarrow.parquet as pq

from quant.data.cache import CacheKey
from quant.data.cache.arrow_ipc import ArrowIpcCache, SimpleDatasetSpec

N_KEYS = 15          # contract-like keys (one day partition each)
N_ROWS = 23_400      # a full 6.5h session at 1 row/second
ROUNDS = 3           # warm-run replay rounds
READS_PER_KEY = 4    # as-of touches per partition per round (entry/manage/close/etc.)
LOOKUPS = 100        # sparse-lookup count for the payload comparison

_BARS = SimpleDatasetSpec("bars", timestamp_column="timestamp", identity_columns=("timestamp",))


def _key(i: int) -> CacheKey:
    return CacheKey.build("stock_bars", "databento", "stock", {"symbol": f"B{i:03d}"}, "cbbo-1s")


def _day_table(rng: np.random.Generator, day: str) -> pa.Table:
    ts = pd.date_range(f"{day} 13:30:00", periods=N_ROWS, freq="s", tz="UTC")
    mid = np.round(100.0 + np.cumsum(rng.choice([0, 0, 0, 0, 0.01, -0.01, 0.02], size=N_ROWS)), 2)
    bid = mid - 0.01 * rng.choice([1, 2], size=N_ROWS).astype(float)
    ask = mid + 0.01 * rng.choice([1, 2], size=N_ROWS).astype(float)
    return pa.table({"timestamp": ts, "bid": bid, "ask": ask, "mid": mid})


def _build_cache(tmp: str) -> ArrowIpcCache:
    cache = ArrowIpcCache(tmp)
    rng = np.random.default_rng(7)
    for i in range(N_KEYS):
        table = _day_table(rng, "2025-03-13")
        start = pd.Timestamp("2025-03-13 13:30:00", tz="UTC")
        end = start + pd.Timedelta(seconds=N_ROWS - 1)
        cache.commit_timeseries(_key(i), _BARS, table, [(start, end)])
    return cache


def _sparse_read_warm_profile(cache: ArrowIpcCache) -> dict[str, float | int]:
    """Replay a warm run's read pattern: READS_PER_KEY at-or-before as-of reads
    per partition per round plus a handful of whole-day reads, and report how
    much partition data is parsed to serve them."""
    begin = pd.Timestamp("2025-03-13 13:30:00", tz="UTC")
    asof_points = pd.Timestamp("2025-03-13", tz="UTC") + pd.Timedelta(
        hours=10 + int(N_ROWS / 3600)  # near the session end
    )
    partition_bytes = sum(p.stat().st_size for p in cache.data_dir.rglob("*.arrow"))
    reads = 0
    parses = 0
    t0 = time.perf_counter()
    for _round in range(ROUNDS):
        for i in range(N_KEYS):
            for j in range(READS_PER_KEY):
                target = begin + pd.Timedelta(hours=j, seconds=10)
                res = cache.read_range(_key(i), _BARS, target - pd.Timedelta(seconds=1), target)
                reads += 1
                if res is not None and res.table.num_rows:
                    parses += 1
        # a whole-day read touches the full session partition once
        cache.read_range(_key(i), _BARS, begin, begin + pd.Timedelta(hours=6))
        reads += 1
        parses += 1
    wall = time.perf_counter() - t0
    asofs_read = parses  # every as-of/whole-day read parses the full partition (IPC)
    distinct = len(list(cache.data_dir.rglob("*.arrow")))
    return {
        "distinct_partitions": distinct,
        "reads": reads,
        "partition_parses": parses,
        "parse_volume_mb": round(parses * partition_bytes / 1024 / 1024, 1),
        "wall_s": round(wall, 3),
        "reads_per_sec": round(reads / wall, 1),
        "avg_partition_kb": round(partition_bytes / max(distinct, 1) / 1024, 1),
        "asofs_read": asofs_read,
    }


def _ipc_vs_parquet(table: pa.Table) -> dict[str, float]:
    """Per-lookup wall time: IPC-zstd whole-file parse vs Parquet-zstd with
    row-group + column pruning, for a 1-row as-of in a 23,400-row partition."""
    with tempfile.TemporaryDirectory() as d:
        ipc_path = f"{d}/part.arrow"
        pq_path = f"{d}/part.parquet"
        with pa.OSFile(ipc_path, "wb") as sink, ipc.new_file(
            sink, table.schema, options=ipc.IpcWriteOptions(compression=pa.Codec("zstd", 3))
        ) as w:
            w.write_table(table)
        pq.write_table(table, pq_path, compression="zstd", row_group_size=60)

        ts = table.column("timestamp").to_numpy(zero_copy_only=False).astype(
            "datetime64[ns]"
        ).astype("int64")
        targets = [int(np.random.default_rng(1).integers(ts[0], ts[-1])) for _ in range(LOOKUPS)]

        # (a) IPC: full-file memory map + parse + range filter.
        t0 = time.perf_counter()
        for t in targets:
            with pa.memory_map(ipc_path, "r") as src:
                ipc_tbl = ipc.open_file(src).read_all()
            lo = int(t) - 1
            hi = int(t)
            mask = (ts >= lo) & (ts <= hi)
            ipc_rows = ipc_tbl.slice(0, 0) if not mask.any() else ipc_tbl  # filter below
        ipc_wall = (time.perf_counter() - t0) / LOOKUPS

        # (b) Parquet: row-group + column pruning via a range predicate filter.
        # The bound must match the timestamp column type (tz-aware ns) so the
        # row-group min/max statistics prune correctly.
        ts_type = table.schema.field("timestamp").type
        t0 = time.perf_counter()
        for t in targets:
            pq.read_table(
                pq_path,
                columns=["timestamp", "bid", "ask", "mid"],
                filters=[
                    [("timestamp", ">=", pa.scalar(int(t) - 1, type=ts_type))],
                    [("timestamp", "<=", pa.scalar(int(t), type=ts_type))],
                ],
            )
        pq_wall = (time.perf_counter() - t0) / LOOKUPS

        return {
            "ipc_zstd_ms": round(ipc_wall * 1000, 2),
            "parquet_zstd_ms": round(pq_wall * 1000, 2),
            "speedup": round(ipc_wall / max(pq_wall, 1e-9), 1),
            "ipc_size_kb": round(os.path.getsize(ipc_path) / 1024, 1),
            "pq_size_kb": round(os.path.getsize(pq_path) / 1024, 1),
        }


def main() -> None:
    print(f"cache_read_benchmark · {N_KEYS}×{N_ROWS}-row partitions · {ROUNDS} rounds")
    with tempfile.TemporaryDirectory() as d:
        cache = _build_cache(d)
        profile = _sparse_read_warm_profile(cache)
        print("\n== warm read profile ==")
        for k, v in profile.items():
            print(f"  {k}: {v}")

        cmp = _ipc_vs_parquet(_day_table(np.random.default_rng(7), "2025-03-13"))
        print("\n== IPC-zstd vs Parquet-zstd sparse lookup (per 1-row as-of) ==")
        for k, v in cmp.items():
            print(f"  {k}: {v}")


if __name__ == "__main__":
    main()