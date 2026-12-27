"""Live monitor emit — non-blocking telemetry into OpenTelemetry.

The live trader's ``Span`` rows are recorded here as OpenTelemetry metrics so
Qi is observable end to end: durations become histograms named
``qi.<span>_ns`` with identifiers (``kind``, ``strategy``) as attributes, so
decide vs. per-strategy series stay separable.

A producer that also emits a *span record* (``kind == "span"``, carrying
``name`` / ``start_ns`` / ``end_ns`` / ``span_id`` / ``parent`` /
``attributes``) gets a real OpenTelemetry span built from it, with the
recorded timestamps and the recorded parent link, so a decision is traceable
end to end. The producer emits the numeric row alongside, so the metric series
keep flowing and nothing is double counted here.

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
    "contexts": {},  # finished span_id -> (SpanContext, end_ns)
    "waiting": {},  # unseen parent span_id -> [span row, ...] in arrival order
    "waiting_count": 0,
}
_histories: dict[str, Any] = {}  # cached Histogram per metric name

# A finished span's context stays addressable by its children for this long,
# so a child that completes long after its parent still links to the right
# trace; anything older is pruned so a long session does not accumulate them.
_SPAN_CONTEXT_RETENTION_NS = 120 * 10**9

# Bound on span rows waiting for a parent that has not completed yet. Children
# complete before their parent, so a burst of frames buffers here briefly; a
# full buffer exports the oldest row as a root rather than dropping it (the
# span survives, its link does not).
_PENDING_SPAN_LIMIT = 1024


def configure(*, meter: Any | None, tracer: Any | None = None) -> None:
    """Adopt the meter and tracer ``configure_telemetry`` built for the lanes."""
    _state["meter"] = meter
    _state["tracer"] = tracer
    _state["contexts"] = {}
    _state["waiting"] = {}
    _state["waiting_count"] = 0
    _histories.clear()


def reset() -> None:
    """Export the spans still waiting for a parent, then clear the lanes."""
    tracer = _state["tracer"]
    if tracer is not None:
        while _state["waiting"]:
            _export_root(tracer, _take_waiting_child())
    configure(meter=None)


def enabled() -> bool:
    """True when a lane is configured (extra ``quant[otel]``)."""
    return _state["meter"] is not None or _state["tracer"] is not None


def emit(event: dict[str, Any]) -> None:
    """Route one normalized monitor row to the lane its ``kind`` belongs to.

    ``kind == "span"`` becomes a real OpenTelemetry span (see
    :func:`_emit_span`). A ``kind`` in the logs lane's closed set
    (``decision``, ``fill``) is a structured record and ships to the log
    bridge the instant the producer generated it. Any other row — including a
    plugin's own ``kind``, which this module knows nothing about — is a numeric
    measurement: numeric fields become histograms named ``qi.<key>`` (unit
    ``ns``), ``kind`` / ``strategy`` become metric attributes, and a row that
    carries no numeric field records nothing. Bookkeeping fields that are not
    measurements (``kind``, ``strategy``, ``ts``, ``emit_wall_ns``) are never
    series.
    """
    kind = event.get("kind")
    if kind == "span":
        _emit_span(event)
        return
    if kind in _logs.LOG_ROW_KINDS:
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


# -----------------------------------------------------------------------------
# Span rows → real OpenTelemetry spans
# -----------------------------------------------------------------------------
def _emit_span(event: dict[str, Any]) -> None:
    """Build a span from one producer row, buffering it until its parent is known.

    The row carries its own clock (``start_ns`` / ``end_ns``) and its own
    parent id, so the span is assembled here with the times and the link the
    producer recorded rather than with the exporter's own clock — a span read
    off the trading thread keeps its real duration and still joins the trace.
    """
    tracer = _state["tracer"]
    if tracer is None:
        return
    parent = event.get("parent")
    if parent is not None and int(parent) not in _state["contexts"]:
        # Children complete before their parent, so the parent context does not
        # exist yet: hold the row until it does (or until it is exported as a
        # root), instead of shipping a span with a broken link.
        _buffer_span(event)
        return
    _export_span(tracer, event)
    _export_waiting_children(tracer, int(event["span_id"]))


def _export_span(tracer: Any, event: dict[str, Any]) -> None:
    """Export one span row with its recorded timestamps and parent link."""
    from opentelemetry.trace import (  # noqa: PLC0415 - optional extra
        NonRecordingSpan,
        set_span_in_context,
    )

    parent = event.get("parent")
    parent_ctx = _state["contexts"].get(int(parent)) if parent is not None else None
    context = (
        set_span_in_context(NonRecordingSpan(parent_ctx[0])) if parent_ctx else None
    )
    span = tracer.start_span(
        str(event.get("name") or "span"),
        context=context,
        start_time=int(event["start_ns"]),
        attributes=event.get("attributes") or None,
    )
    span.end(end_time=int(event["end_ns"]))
    end_ns = int(event["end_ns"])
    # The context is kept for children that complete after this span ended.
    _state["contexts"][int(event["span_id"])] = (span.get_span_context(), end_ns)
    cutoff = end_ns - _SPAN_CONTEXT_RETENTION_NS
    for stale in [sid for sid, (_, end) in _state["contexts"].items() if end < cutoff]:
        del _state["contexts"][stale]


def _export_root(tracer: Any, event: dict[str, Any]) -> None:
    """Export a buffered row whose parent never arrived as a trace root."""
    root: dict[str, Any] = {**event, "parent": None}
    _export_span(tracer, root)
    _export_waiting_children(tracer, int(root["span_id"]))


def _buffer_span(event: dict[str, Any]) -> None:
    """Hold a row whose parent context is not known yet."""
    _state["waiting"].setdefault(int(event["parent"]), []).append(event)
    _state["waiting_count"] += 1
    while _state["waiting_count"] > _PENDING_SPAN_LIMIT:
        _export_root(_state["tracer"], _take_waiting_child())


def _take_waiting_child() -> dict[str, Any]:
    """Pop the oldest buffered row (arrival order across parent buckets)."""
    rows = next(iter(_state["waiting"].values()))
    event = rows.pop(0)
    _state["waiting_count"] -= 1
    if not rows:
        del _state["waiting"][int(event["parent"])]
    return event


def _export_waiting_children(tracer: Any, span_id: int) -> None:
    """Export the rows that were waiting for the just-finished *span_id*."""
    pending = [_state["waiting"].pop(span_id, [])]
    _state["waiting_count"] -= len(pending[0])
    while pending:
        for child in pending.pop():
            _export_span(tracer, child)
            nested = _state["waiting"].pop(int(child["span_id"]), [])
            _state["waiting_count"] -= len(nested)
            if nested:
                pending.append(nested)


__all__ = ["configure", "emit", "enabled", "reset"]
