"""The telemetry lane's budget on the decision hot path.

Three guarantees stand between the observability lane and the pipeline:

* **Batch only.** Every installed processor batches, so the exporter runs on a
  thread the SDK owns — never inside ``emit`` or ``span.end()`` on the thread
  that made the decision.
* **Off means off.** ``configure_telemetry`` returns ``None`` when no exporter
  is configured, and a ``Span`` with ``emit=None`` reads one monotonic clock
  and nothing else: no span identity, no wall clock, no row allocated.
* **A microsecond-scale budget.** One timed span through the installed lane
  costs a few microseconds; the ceiling asserted below sits two orders of
  magnitude above the measured p50, so machine load cannot breach it while an
  exporter put back on the caller's thread would.

The span (trace) lane additionally builds one SDK span per span record on the
caller's thread — the SDK's own cost, tens of microseconds, paid once per
decision. The budget here measures the per-frame record lane: the numeric row
and the structured ``decision`` / ``fill`` row every frame crosses, whose
exporters drain on the SDK's threads.
"""

from __future__ import annotations

import math
import threading
import time

import pytest
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import (
    BatchLogRecordProcessor,
    SimpleLogRecordProcessor,
)
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor

import quant.monitor as monitor_mod
from quant.monitor import configure_telemetry
from quant.monitor import emit as emit_lane
from quant.monitor import logs as logs_lane
from quant.observability import Span, SpanName

# Iterations of the timed loop: enough samples for a p99 to mean something and
# few enough that the test stays a few milliseconds on any machine.
_ITERATIONS = 3000

# The ceiling one timed span may cost at p99 (ns). A console exporter on the
# caller's thread writes a serialized batch per row and would approach this.
_P99_BUDGET_NS = 200_000

_SERVICE = "qi-hot-path"


@pytest.fixture(autouse=True)
def _clean_lane(monkeypatch: pytest.MonkeyPatch):
    """Start and end every test with no lane built and no ambient exporter."""
    for name in ("QI_MONITOR_EXPORTER", "OTEL_EXPORTER_OTLP_ENDPOINT"):
        monkeypatch.delenv(name, raising=False)
    monitor_mod._shutdown()
    emit_lane.reset()
    logs_lane.reset()
    yield
    monitor_mod._shutdown()
    emit_lane.reset()
    logs_lane.reset()


def _providers() -> tuple[object, ...]:
    """The providers the last configuration built, in build order."""
    return monitor_mod._state["providers"]


def _percentile(samples: list[int], fraction: float) -> int:
    """The nearest-rank *fraction* sample of an ascending *samples* list."""
    return samples[max(0, math.ceil(fraction * len(samples)) - 1)]


def test_installed_lanes_batch_and_never_export_inline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every lane drains on the SDK's own threads — none exports inline."""
    built_inline: list[str] = []

    def _inline_processor(*_args: object, **_kwargs: object) -> None:
        built_inline.append("Simple*")
        raise AssertionError("a Simple* processor exports on the decision thread")

    # A lane that ever reaches for a synchronous processor fails here, at
    # build time, rather than on a live decision.
    monkeypatch.setattr(
        "opentelemetry.sdk.trace.export.SimpleSpanProcessor", _inline_processor
    )
    monkeypatch.setattr(
        "opentelemetry.sdk._logs.export.SimpleLogRecordProcessor", _inline_processor
    )

    sink = configure_telemetry(exporter="console", service_name=_SERVICE)
    assert sink is emit_lane.emit
    assert built_inline == []

    providers = _providers()
    tracer_provider = next(p for p in providers if isinstance(p, TracerProvider))
    logger_provider = next(p for p in providers if isinstance(p, LoggerProvider))
    meter_provider = next(p for p in providers if isinstance(p, MeterProvider))

    # ``TracerProvider`` fan-out is a SynchronousMultiSpanProcessor, whose
    # children are the processors whose ``on_end`` runs inside ``span.end()``.
    span_processors = tracer_provider._active_span_processor._span_processors
    log_processors = logger_provider._multi_log_record_processor._log_record_processors
    inline = (SimpleSpanProcessor, SimpleLogRecordProcessor)
    assert not [p for p in (*span_processors, *log_processors) if isinstance(p, inline)]
    assert all(isinstance(p, BatchSpanProcessor) for p in span_processors)
    assert all(isinstance(p, BatchLogRecordProcessor) for p in log_processors)
    # Metrics have no batch processor: a reader is periodic or it is inline.
    assert all(
        isinstance(reader, PeriodicExportingMetricReader)
        for reader in meter_provider._metric_readers
    )


def test_off_means_off() -> None:
    """No exporter returns no hook, and an unhooked span only times itself."""
    assert configure_telemetry(exporter="none") is None
    assert _providers() == ()

    span = Span(SpanName.DECIDE, event={"kind": "decide"})
    with span:
        pass

    assert span.elapsed_ns() >= 0
    # Nothing but the duration was measured: no span identity allocated and no
    # wall clock read, so an unobserved span costs two ``perf_counter_ns``.
    assert span._span_id is None
    assert span._started_ns is None


def test_decide_span_stays_within_the_hot_path_budget() -> None:
    """One timed span through the installed lane costs microseconds, not a batch.

    The lane is configured with the console exporter, so every record the loop
    produces is queued to a batch processor exactly as it would be in a live
    run. Times are taken around the ``Span`` block only, and the lane is shut
    down afterwards: the assertion must not be able to pass by leaving an
    exporter running on this thread.
    """
    threads_before = {thread.name for thread in threading.enumerate()}
    sink = configure_telemetry(
        exporter="console", service_name=_SERVICE, metrics=False, traces=False
    )
    assert sink is emit_lane.emit

    samples: list[int] = []
    for _ in range(_ITERATIONS):
        event = {"kind": "decision", "strategy": "example_equity"}
        start = time.perf_counter_ns()
        with Span(SpanName.DECIDE, emit=sink, event=event):
            pass
        samples.append(time.perf_counter_ns() - start)
    samples.sort()

    # Flush and join the export threads before measuring anything else, so the
    # test leaves no background thread behind.
    monitor_mod._shutdown()
    assert {thread.name for thread in threading.enumerate()} <= threads_before

    p99 = _percentile(samples, 0.99)
    assert p99 < _P99_BUDGET_NS, (
        f"p99 {p99}ns over {_ITERATIONS} decide spans breaches the "
        f"{_P99_BUDGET_NS}ns budget (p50 {_percentile(samples, 0.50)}ns); an "
        "exporter or a queue flush is running on the decision thread"
    )
