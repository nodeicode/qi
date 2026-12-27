"""Live monitor emit — non-blocking telemetry into OpenTelemetry.

The live trader's ``Span`` rows are recorded here as OpenTelemetry metrics so
Qi is observable end to end: durations become histograms named
``qi.<span>_ns`` with identifiers (``kind``, ``strategy``) as attributes, so
decide vs. per-strategy series stay separable.

Structured *record* rows are not measurements: an event whose ``kind`` is in
the logs lane's closed set (``decision``, ``fill``) is routed to the
OpenTelemetry log bridge (``quant.live.monitor.logs``) the moment the producer
generated it, and never touches the metrics lane.

The lanes are built once by ``quant.live.monitor.configure_telemetry``, which
hands this module the meter to record into and the tracer span rows become
spans on. This module never builds a provider of its own: the exporter, the
endpoint and the ``Resource`` identity are arguments of that one call, never
whatever ``OTEL_*`` environment happened to be set when the first event was
emitted. Until a lane is configured ``emit`` is a no-op and ``enabled()`` is
False, so a process that never configures telemetry exports nothing at all.
"""

from __future__ import annotations

from typing import Any

from quant.live.monitor import logs as _logs

# Mutable module state (a dict rather than rebinding globals) so the configured
# meter can be swapped without ``global`` statements, which the strict quality
# gate rejects.
_state: dict[str, Any] = {
    "meter": None,  # OTel Meter handed over by ``configure``
    "tracer": None,  # OTel Tracer handed over by ``configure``
}
_histories: dict[str, Any] = {}  # cached Histogram per metric name


def configure(*, meter: Any | None, tracer: Any | None = None) -> None:
    """Adopt the meter and tracer ``configure_telemetry`` built for the lanes."""
    _state["meter"] = meter
    _state["tracer"] = tracer
    _histories.clear()


def reset() -> None:
    """Drop the configured lanes so a reconfiguration starts clean (tests)."""
    configure(meter=None)


def enabled() -> bool:
    """True when a lane is configured (extra ``quant[otel]``)."""
    return _state["meter"] is not None or _state["tracer"] is not None


def emit(event: dict[str, Any]) -> None:
    """Record normalized monitor rows into the meter.

    Structured record rows — events whose ``kind`` is in the logs lane's
    closed set (``decision`` and ``fill``) — are routed to the OpenTelemetry log
    bridge the instant the producer generated them. Everything else is a numeric
    measurement: numeric fields become histograms named ``qi.<key>`` (unit
    ``ns``); ``kind`` / ``strategy`` become metric attributes. Bookkeeping
    fields that are not measurements (``kind``, ``strategy``, ``ts``,
    ``emit_wall_ns``) are not recorded as series.
    """
    if event.get("kind") in _logs.LOG_ROW_KINDS:
        _logs.emit(event)
        return
    meter = _state["meter"]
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


__all__ = ["configure", "emit", "enabled", "reset"]
