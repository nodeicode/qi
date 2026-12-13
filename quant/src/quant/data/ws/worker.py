"""Single-writer plumbing for live bar ingestion.

``BarWorker`` owns the queue + worker thread that deliver minute bars and seed
jobs to a ``BarSink`` (the aggregator). Providers' socket threads only call
``publish``; the aggregator is only ever mutated by this worker thread — or, when
no worker is running (tests), by direct synchronous calls — so the store stays
single-writer while readers snapshot-slice without locks.
"""

from __future__ import annotations

import logging
import queue
import threading

from quant.data.ws.protocols import BarSink, MinuteBar

_LOGGER = logging.getLogger(__name__)


class BarWorker:
    """Thread-safe fan-in: any thread may enqueue; one worker thread consumes."""

    def __init__(self, sink: BarSink) -> None:
        self._sink = sink
        self._q: queue.Queue = queue.Queue()
        self._thread: threading.Thread | None = None
        # Set after every applied write so read-side waiters (the edge wait in
        # get_historical_data) wake on progress instead of polling blindly.
        self._settle = threading.Event()
        # Heartbeat counters: items drained from the queue vs. items that
        # failed on the sink. A poison item is logged + counted, never allowed
        # to stall the queue (the worker keeps draining).
        self._processed: int = 0
        self._errors: int = 0
        self._counts_lock = threading.Lock()

    def heartbeat(self) -> dict[str, int]:
        """A worker health snapshot: drained items vs. sink failures.

        A non-zero ``errors`` means poison items are being dropped (each is
        logged); the queue keeps draining either way, so ``processed`` counts
        every drained item — including the failed ones.
        """
        with self._counts_lock:
            return {"processed": self._processed, "errors": self._errors}

    def publish(self, bar: MinuteBar, interval: str) -> None:
        """Called by a provider's socket thread; never runs aggregator code."""
        self._q.put(("minute", (bar, interval)))

    def request_seed(self, feed, frame, seed_end=None, *, adjustment="all") -> None:
        """Thread-safe seed request (warmup); applied by the worker thread."""
        self._q.put(("seed", (feed, frame, seed_end, adjustment)))

    def request_merge(self, feed, frame, *, adjustment="all") -> None:
        """Thread-safe extend request (head/interior heal); applied by the worker."""
        self._q.put(("merge", (feed, frame, adjustment)))

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run, name="ws-bar-worker", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        """Drain pending work, then stop the worker (idempotent)."""
        self._q.put(("stop", None))
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None

    def _run(self) -> None:
        while True:
            kind, payload = self._q.get()
            if kind == "stop":
                return
            try:
                if kind == "minute":
                    self._sink.on_minute(*payload)
                elif kind == "seed":
                    self._sink.seed(
                        payload[0], payload[1], payload[2], adjustment=payload[3]
                    )
                elif kind == "merge":
                    self._sink.merge(payload[0], payload[1], adjustment=payload[2])
            except Exception:
                _LOGGER.exception("bar worker error")
                with self._counts_lock:
                    self._errors += 1
            finally:
                with self._counts_lock:
                    self._processed += 1
                self._settle.set()
