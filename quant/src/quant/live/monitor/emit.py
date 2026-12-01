"""Live monitor emit — non-blocking telemetry into OpenTelemetry.

The live trader's ``Span`` rows and heartbeat events are recorded here as
OpenTelemetry metrics so Qi is observable end to end by default: durations
become histograms named ``qi.<span>_ns`` with identifiers (``kind``,
``strategy``) as attributes, so heartbeat vs. decide vs. per-strategy series
stay separable.

Backed by the ``opentelemetry-sdk`` packages (extra ``quant[otel]``). The
export destination is configured by ``QI_MONITOR_EXPORTER``:

* ``console`` (default) — a ``ConsoleMetricExporter`` writes each periodic
  batch to stdout. Zero setup, always works, ideal for local/paper runs.
* ``otlp`` — an HTTP OTLP exporter sends batches to
  ``OTEL_EXPORTER_OTLP_METRICS_ENDPOINT`` (or the standard OTLP env),
  suitable for a collector / dashboard in production.

Export runs on the SDK's own background thread; ``emit`` is a cheap
synchronous ``histogram.record`` on the hot path and never blocks. When the
extra is absent, ``emit`` is a no-op, ``enabled()`` is False, and the trader
behaves identically while logging how to enable monitoring.
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)

# Mutable module state (a dict rather than rebinding globals) so the cached
# Meter/MeterProvider can be swapped without ``global`` statements, which the
# strict quality gate rejects.
_state: dict[str, Any] = {
    "meter": None,  # OTel Meter, built once on first emit
    "provider": None,  # holds the MeterProvider so exports stay alive
    "missing": False,  # True once OpenTelemetry import failed (warn once)
}
_histories: dict[str, Any] = {}  # cached Histogram per metric name


def _build_meter() -> tuple[Any, Any]:
    """Construct a MeterProvider + Meter for the configured exporter."""
    from opentelemetry import metrics as otel_metrics
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.metrics.export import (
        ConsoleMetricExporter,
        PeriodicExportingMetricReader,
    )

    if os.environ.get("QI_MONITOR_EXPORTER", "console") == "otlp":
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (
            OTLPMetricExporter,
        )

        exporter: Any = OTLPMetricExporter()
    else:
        exporter = ConsoleMetricExporter()
    reader = PeriodicExportingMetricReader(exporter, export_interval_millis=15_000)
    provider = MeterProvider(metric_readers=[reader])
    otel_metrics.set_meter_provider(provider)
    return provider.get_meter("qi", "0.1.0"), provider


def _ensure_meter() -> Any | None:
    """Return the meter, building it lazily once; None if unavailable."""
    if _state["meter"] is not None:
        return _state["meter"]
    if _state["missing"]:
        return None
    try:
        meter, provider = _build_meter()
        _state["meter"] = meter
        _state["provider"] = provider
        _histories.clear()
    except Exception as exc:  # pragma: no cover - environment dependent
        _state["missing"] = True
        logger.warning(
            "[MONITOR] OpenTelemetry unavailable; telemetry is a no-op: %s", exc
        )
        _state["meter"] = None
    return _state["meter"]


def reset() -> None:
    """Clear module state so the meter is rebuilt on the next emit (tests)."""
    _state["meter"] = None
    _state["provider"] = None
    _state["missing"] = False
    _histories.clear()


def enabled() -> bool:
    """True when an OpenTelemetry meter is live (extra ``quant[otel]``)."""
    return _ensure_meter() is not None


def emit(event: dict[str, Any]) -> None:
    """Record normalized monitor rows into the meter.

    Numeric fields become histograms named ``qi.<key>`` (unit ``ns``);
    ``kind`` / ``strategy`` become metric attributes. Bookkeeping fields that
    are not measurements (``kind``, ``strategy``, ``ts``, ``emit_wall_ns``)
    are not recorded as series.
    """
    meter = _ensure_meter()
    if meter is None:
        return

    attributes: dict[str, str] = {}
    for tag in ("kind", "strategy"):
        value = event.get(tag)
        if value is not None:
            attributes[tag] = str(value)

    for key, value in event.items():
        if key in ("kind", "strategy", "ts", "emit_wall_ns"):
            continue
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            hist = _histories.get(key)
            if hist is None:
                hist = meter.create_histogram(
                    f"qi.{key}",
                    unit="ns",
                    description=f"{key} observed in the live loop",
                )
                _histories[key] = hist
            hist.record(float(value), attributes=attributes or None)


def ns() -> int:
    """Monotonic nanosecond counter for span timing."""
    return time.perf_counter_ns()


def wall_ns() -> int:
    """Wall-clock nanoseconds for correlation / queue lag."""
    return time.time_ns()


__all__ = ["emit", "enabled", "ns", "reset", "wall_ns"]
