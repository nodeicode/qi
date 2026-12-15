"""Unit tests for quant.live.monitor emit — the OpenTelemetry consumer.

The hot-path ``emit`` is the built-in OpenTelemetry backend (extra
``quant[otel]``): numeric fields become ``qi.*`` histograms with ``kind`` /
``strategy`` attributes. When OpenTelemetry is unavailable the module is a
no-op and ``enabled()`` is False, so the SDK behaves identically.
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
    """Return a reader backed by an injected meter via the build hook."""
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import InMemoryMetricReader

    reader = InMemoryMetricReader()
    provider = MeterProvider(metric_readers=[reader])
    meter = provider.get_meter("test", "0.0.1")
    monkeypatch.setattr(emit_mod, "_build_meter", lambda: (meter, provider))
    emit_mod.reset()
    return reader


def test_emit_noop_without_opentelemetry(monkeypatch):
    """Without the otel extra, emit is a no-op and enabled() is False."""

    def _fail(*_args, **_kwargs):
        raise ImportError("opentelemetry not installed")

    monkeypatch.setattr(emit_mod, "_build_meter", _fail)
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
