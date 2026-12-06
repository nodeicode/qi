"""BarWorker heartbeat counters — poison items are counted, never stalling.

The worker drains the queue no matter what the sink does; a failing item is
logged and surfaced on :meth:`BarWorker.heartbeat` so monitoring sees the
poison rate instead of a silent drop.
"""

from __future__ import annotations

import time

import pandas as pd

from quant.data.ws.protocols import MinuteBar
from quant.data.ws.worker import BarWorker


def _mb() -> MinuteBar:
    return MinuteBar(
        symbol="SPY",
        timestamp=pd.Timestamp("2025-01-02 14:30"),
        open=100.0,
        high=101.0,
        low=99.0,
        close=100.5,
        volume=1000.0,
    )


class _FlakySink:
    """Fails on the first minute bar, succeeds afterwards."""

    def __init__(self) -> None:
        self.calls: int = 0

    def on_minute(self, bar, interval: str = "15m") -> None:
        self.calls += 1
        if self.calls == 1:
            raise ValueError("poison bar")


def _wait_processed(
    worker: BarWorker, target: int, timeout: float = 5.0
) -> dict[str, int]:
    """Poll the heartbeat until *target* items drained (bounded)."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        hb = worker.heartbeat()
        if hb["processed"] >= target:
            return hb
        time.sleep(0.01)
    return worker.heartbeat()


def test_heartbeat_starts_clean() -> None:
    worker = BarWorker(_FlakySink())
    assert worker.heartbeat() == {"processed": 0, "errors": 0}


def test_worker_counts_poison_items_and_keeps_draining() -> None:
    sink = _FlakySink()
    worker = BarWorker(sink)
    worker.start()
    worker.publish(_mb(), "1m")  # poison -> counted as an error
    worker.publish(_mb(), "1m")  # handled normally
    try:
        hb = _wait_processed(worker, 2)
    finally:
        worker.stop()

    assert hb == {"processed": 2, "errors": 1}
    assert sink.calls == 2  # the queue kept draining past the poison item
