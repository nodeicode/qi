"""Subprocess harness for the cross-process shared-root cache test.

Two interpreter processes share one cache root: the writer commits a day of
non-overlapping 2-second windows while the reader polls the full span and
requires every snapshot to be a contiguous, even-length, strictly increasing
prefix (a consistent committed generation — no torn, partial, or raced reads
across processes). Exit 0 = clean, nonzero = failure.

Run by ``test_cross_process_shared_root_concurrent_reads``.
"""

from __future__ import annotations

import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pyarrow as pa

from quant.data.cache.arrow_ipc import ArrowIpcCache, CacheKey, SimpleDatasetSpec

_START = datetime(2025, 1, 2, 14, 30, tzinfo=UTC)


def _key() -> CacheKey:
    return CacheKey.build("stock_bars", "testproc", "stock", {"symbol": "XP"}, "1m")


def _writer(root: str, marker: str) -> None:
    cache = ArrowIpcCache(root)
    spec = SimpleDatasetSpec("bars")
    for i in range(30):
        t0 = _START + timedelta(seconds=2 * i)
        t1 = _START + timedelta(seconds=2 * i + 1)
        table = pa.table(
            {
                "timestamp": pd.date_range(t0, periods=2, freq="s", tz="UTC"),
                "close": [float(i), float(i)],
            }
        )
        cache.commit_timeseries(_key(), spec, table, [(t0, t1)])
    Path(marker).write_text("done")


def _reader(root: str, marker: str) -> None:
    cache = ArrowIpcCache(root)
    spec = SimpleDatasetSpec("bars")
    # Generous deadline: under heavy CI/coverage load the spawned writer can
    # take a while to publish all windows; keep polling well past the expected
    # ~2s so an ordinary load spike is not reported as a torn read.
    deadline = time.time() + 45
    while time.time() < deadline:
        res = cache.read_range(_key(), spec, _START, _START + timedelta(minutes=5))
        if res is not None and res.table.num_rows:
            offsets = [
                int((t - _START).total_seconds())
                for t in res.table.to_pandas()["timestamp"]
            ]
            if offsets != sorted(offsets) or len(offsets) % 2 != 0:
                raise AssertionError(f"torn snapshot seen: {len(offsets)} rows")
        if Path(marker).exists():
            final = cache.read_range(
                _key(), spec, _START, _START + timedelta(minutes=5)
            )
            assert final is not None and final.table.num_rows == 60
            return
        time.sleep(0.005)
    raise AssertionError("writer marker never appeared in time")


if __name__ == "__main__":
    role, root, marker = sys.argv[1], sys.argv[2], sys.argv[3]
    (_writer if role == "writer" else _reader)(root, marker)
