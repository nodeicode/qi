"""Unit tests for quant.live.monitor emit — the OpenTelemetry consumer.

The hot-path ``emit`` is the built-in OpenTelemetry backend (extra
``quant[otel]``): numeric fields become ``qi.*`` histograms with ``kind`` /
``strategy`` attributes. The lane is built by
``quant.live.monitor.configure_telemetry`` and handed here by ``configure``;
until then the module is a no-op and ``enabled()`` is False.
"""

from __future__ import annotations

import pytest

import quant.live.monitor.emit as emit_mod


@pytest.fixture(autouse=True)
def _reset_emit_globals():
    """Ensure emit module globals do not leak across tests."""
    emit_mod.reset()
    yield
    emit_mod.reset()


def _metric_rows(reader) -> list[tuple[str, dict, float]]:
    """Flatten an InMemoryMetricReader's data into (name, attrs, sum) rows.

    A reader with nothing collected returns ``None`` — the empty list.
    """
    data = reader.get_metrics_data()
    if data is None:
        return []
    rows: list[tuple[str, dict, float]] = []
    for rm in data.resource_metrics:
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                for point in metric.data.data_points:
                    rows.append((metric.name, dict(point.attributes), point.sum))
    return rows


def _install_meter(monkeypatch):
    """Configure the lane with a meter backed by an in-memory reader."""
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("test", "0.0.1")
    emit_mod.configure(meter=meter)
    return reader


def test_unconfigured_emit_is_a_noop():
    """A process that configures no exporter records nothing and enables nothing."""
    emit_mod.emit({"kind": "signal_evaluated", "ticker": "SPY"})  # must not raise
    emit_mod.emit({"kind": "heartbeat", "main_loop_lag_ns": 12})  # must not raise
    assert emit_mod.enabled() is False


def test_emit_records_histogram_with_attributes(monkeypatch):
    reader = _install_meter(monkeypatch)
    emit_mod.emit({"kind": "decide", "strategy": "example_equity", "decide_ns": 1234})
    rows = _metric_rows(reader)
    assert (
        "qi.decide_ns",
        {"kind": "decide", "strategy": "example_equity"},
        1234.0,
    ) in rows


def test_emit_records_heartbeat_separately(monkeypatch):
    reader = _install_meter(monkeypatch)
    emit_mod.emit({"kind": "heartbeat", "main_loop_lag_ns": 5})
    rows = _metric_rows(reader)
    assert ("qi.main_loop_lag_ns", {"kind": "heartbeat"}, 5.0) in rows


def test_emit_ignores_bookkeeping_fields(monkeypatch):
    """ts / emit_wall_ns / kind / strategy are attributes, not series."""
    reader = _install_meter(monkeypatch)
    emit_mod.emit(
        {
            "kind": "decide",
            "strategy": "example_equity",
            "ts": "2026-01-01T00:00:00+00:00",
            "emit_wall_ns": 8888,
            "decide_ns": 7,
        }
    )
    names = [row[0] for row in _metric_rows(reader)]
    assert names == ["qi.decide_ns"]


def test_emit_accumulates_reusable_histogram(monkeypatch):
    reader = _install_meter(monkeypatch)
    emit_mod.emit({"kind": "decide", "decide_ns": 100})
    emit_mod.emit({"kind": "decide", "decide_ns": 300})
    rows = _metric_rows(reader)
    # A single histogram series accumulates both recordings into its sum.
    qi = [sum for name, _attrs, sum in rows if name == "qi.decide_ns"]
    assert qi == [400.0]


def test_emit_routes_structured_records_to_logs_lane(monkeypatch):
    """Decision/fill rows go to the log bridge, never to metric histograms."""
    reader = _install_meter(monkeypatch)
    landed: list[dict] = []

    def _capture(event):
        landed.append(event)

    monkeypatch.setattr("quant.live.monitor.logs.emit", _capture)
    event = {
        "kind": "decision",
        "strategy": "example_equity",
        "now": "2026-01-01T00:00:00",
        "decisions": [],
        "fills": [],
    }
    fill = {
        "kind": "fill",
        "strategy": "example_equity",
        "now": "2026-01-01T00:00:00",
        "side": "buy",
        "qty": 2.5,
    }
    emit_mod.emit(event)
    emit_mod.emit(fill)
    assert landed == [event, fill]  # forwarded verbatim, immediately
    assert _metric_rows(reader) == []  # and not double-recorded as metrics


def test_emit_keeps_measurement_rows_off_the_logs_lane(monkeypatch):
    """A numeric measurement (heartbeat/decide) never touches the log bridge."""
    _install_meter(monkeypatch)
    landed: list[dict] = []
    monkeypatch.setattr("quant.live.monitor.logs.emit", landed.append)
    emit_mod.emit({"kind": "heartbeat", "main_loop_lag_ns": 5})
    emit_mod.emit({"kind": "decide", "strategy": "example_equity", "decide_ns": 7})
    assert landed == []


# ===========================================================================
# Span rows — real OpenTelemetry spans with the recorded times and links
# ===========================================================================


def _install_tracer():
    """Configure the lane with a tracer whose exporter records spans in memory."""
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter,
    )

    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=Resource.create({"service.name": "qi-test"}))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    emit_mod.configure(meter=None, tracer=provider.get_tracer("test", "0.0.1"))
    return exporter, provider


def _span_row(
    name: str, span_id: int, *, parent: int | None, start_ns: int, end_ns: int
) -> dict:
    return {
        "kind": "span",
        "name": name,
        "start_ns": start_ns,
        "end_ns": end_ns,
        "span_id": span_id,
        "parent": parent,
        "attributes": {"strategy": "example_equity"},
    }


def test_nested_span_rows_become_a_parent_child_trace():
    """A child row that arrives first is buffered, then links to its parent,
    and both spans keep the timestamps the producer recorded."""
    exporter, provider = _install_tracer()
    child = _span_row("decide", 2, parent=1, start_ns=1_000_000, end_ns=2_000_000)
    parent = _span_row(
        "tick_elapsed", 1, parent=None, start_ns=900_000, end_ns=3_000_000
    )

    emit_mod.emit(child)  # children complete before their parent
    assert exporter.get_finished_spans() == ()  # held until the parent is known
    emit_mod.emit(parent)

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert set(spans) == {"decide", "tick_elapsed"}
    assert spans["decide"].start_time == 1_000_000
    assert spans["decide"].end_time == 2_000_000
    assert spans["decide"].parent.span_id == spans["tick_elapsed"].context.span_id
    assert spans["tick_elapsed"].parent is None
    assert spans["decide"].attributes["strategy"] == "example_equity"
    provider.shutdown()


def test_root_span_row_exports_immediately():
    """A row with no parent is a trace root and needs no buffering."""
    exporter, provider = _install_tracer()
    emit_mod.emit(_span_row("decide", 7, parent=None, start_ns=10, end_ns=20))
    (span,) = exporter.get_finished_spans()
    assert (span.name, span.start_time, span.end_time) == ("decide", 10, 20)
    assert span.parent is None
    provider.shutdown()


def test_orphan_span_row_exports_as_a_root():
    """A row whose parent never arrives is kept as a root, not dropped."""
    exporter, provider = _install_tracer()
    emit_mod.emit(_span_row("decide", 2, parent=1, start_ns=10, end_ns=20))
    emit_mod.reset()  # flush what is still waiting for a parent

    (span,) = exporter.get_finished_spans()
    assert span.name == "decide"
    assert span.parent is None
    provider.shutdown()


def test_span_rows_are_not_recorded_as_metrics(monkeypatch):
    """A span row goes to the tracer lane only — never into a histogram."""
    reader = _install_meter(monkeypatch)
    emit_mod.emit(_span_row("decide", 2, parent=None, start_ns=10, end_ns=20))
    assert _metric_rows(reader) == []


def test_emit_ignores_unknown_kind_but_keeps_measurements(monkeypatch):
    """A plugin's own ``kind`` is not a lane: it records nothing on its own,
    and its numeric keys still reach the metric series."""
    reader = _install_meter(monkeypatch)
    emit_mod.emit({"kind": "plugin_row", "payload": {"ticker": "SPY"}})
    assert _metric_rows(reader) == []

    emit_mod.emit({"kind": "plugin_row", "plugin_lag_ns": 42})
    assert (
        "qi.plugin_lag_ns",
        {"kind": "plugin_row"},
        42.0,
    ) in _metric_rows(reader)


def test_span_records_round_trip_into_a_parent_child_trace():
    """A nested ``Span`` pair reaches the exporter as a parent/child trace.

    The producer emits the rows on the caller's thread; the lane turns them
    into spans with the recorded links, so a decision is traceable end to end.
    """
    from quant.observability import Span, SpanName

    exporter, provider = _install_tracer()
    with (
        Span(SpanName.TICK_ELAPSED, emit=emit_mod.emit, attributes={"frame": "1"}),
        Span(SpanName.DECIDE, emit=emit_mod.emit, attributes={"frame": "1"}),
    ):
        pass

    spans = {span.name: span for span in exporter.get_finished_spans()}
    assert set(spans) == {"tick_elapsed", "decide"}
    assert spans["decide"].parent.span_id == spans["tick_elapsed"].context.span_id
    assert spans["tick_elapsed"].parent is None
    assert spans["decide"].attributes["frame"] == "1"
    provider.shutdown()
