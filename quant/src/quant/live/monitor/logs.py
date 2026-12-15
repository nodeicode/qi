"""Live logs bridge — OpenTelemetry log records for the trader and strategies.

Everything that is a *record* rather than a measurement — a strategy's
deterministic per-frame decision row, a trader or strategy log line — is
shipped here as an OpenTelemetry log record the instant it is produced. The
metrics lane (``emit.py``) carries the ``qi.*_ns`` timing series; this logs
lane carries what happened. Both share the ``quant[otel]`` extra, the
``QI_MONITOR_EXPORTER`` destination, and the absent-extra no-op contract, so a
live run is observable end to end by default and disabled by ``MONITOR=0``.

Two entry points cover both producers:

* :func:`install` — the stdlib-logging bridge. Attaches one in-repo
  ``logging.Handler`` to the trader/strategy loggers (idempotently); every
  ``logger.*`` call becomes an OTel log record in real time. The SDK's
  ``BatchLogRecordProcessor`` drains on its own thread, so ``logging`` never
  blocks the producer. Built in-repo instead of the SDK's deprecated
  ``LoggingHandler`` so the exact attribute set is controlled and no
  deprecated surface ships.
* :func:`emit` — the structured-row path. The monitor consumer routes
  registered record kinds (``decision``) here the moment the producer
  generated them; each becomes one OTel log record with the row's primitives
  as filtering attributes and the full row as a compact-JSON body.

Export destination mirrors the metrics lane: ``console`` (default) writes
batches to stdout; ``otlp`` sends to ``OTEL_EXPORTER_OTLP_LOGS_ENDPOINT`` (or
the standard OTLP env). ``quant[otel]`` absent → :func:`install` returns
``False`` and :func:`emit` is a no-op; the SDK otherwise behaves identically.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import time
from typing import Any

logger = logging.getLogger(__name__)

# Mutable module state (a dict rather than rebinding globals) so the cached
# provider can be swapped without ``global`` statements, which the strict
# quality gate rejects. Mirrors ``emit.py``'s lazy-build state machine.
_state: dict[str, Any] = {
    "provider": None,  # SDK LoggerProvider, built once on first use
    "sdk_logger": None,  # the base-name SDK Logger created from the provider
    "bridge": None,  # the stdlib handler attached to loggers by ``install``
    "missing": False,  # True once the OpenTelemetry import failed (warn once)
}

# Loggers already bridged, keyed by object id: ``install`` may be called from
# several wiring points (trader boot, later config updates), and re-attaching
# the same handler to one logger must be a no-op rather than a duplicate line.
_BRIDGED: set[int] = set()

# The ``kind`` values the metrics lane routes here: a producer event tagged
# with one of these is a structured record, not a numeric measurement. A
# closed set, mirroring the SpanName-registry contract — a producer can never
# invent an off-registry kind that lands in the wrong lane.
LOG_ROW_KINDS: frozenset[str] = frozenset({"decision", "fill"})

# Stdlib levelno → OTel SeverityNumber value (semantic-convention severity
# ladder). Stored as ints so this module imports without OpenTelemetry; the
# enum is materialized lazily at emit time. 5/9/13/17/21 = DEBUG/INFO/WARN/
# ERROR/FATAL.
_STDLIB_SEVERITY: dict[int, int] = {
    logging.DEBUG: 5,
    logging.INFO: 9,
    logging.WARNING: 13,
    logging.ERROR: 17,
    logging.CRITICAL: 21,
}
# Fall back to INFO severity for any level not mapped above.
_DEFAULT_SEVERITY: int = 9

# How long the SDK batch processor waits before exporting a queued batch (ms).
# Short enough to feel real-time for a bar-driven strategy; large enough that
# an occasional record is a single queued operation on the hot path.
_EXPORT_INTERVAL_MS: int = 1_000

# The severity gate for bridged log records, read once at import so the bridge
# is configured consistently for the process lifetime (the console and file
# handlers in ``setup_logging`` keep their own independent levels).
_BRIDGE_LEVEL: int = getattr(
    logging, os.environ.get("LOG_LEVEL", "INFO").upper(), logging.INFO
)


class _LogBridgeHandler(logging.Handler):
    """A stdlib handler forwarding each log record to the OTel logs lane.

    Built in-repo instead of the SDK's deprecated ``LoggingHandler`` so the
    hot path controls exactly which fields become attributes (no wholesale
    ``record.__dict__`` dump) and no deprecated surface ships. The logger name
    is the attribute set; the formatted message is the OTel body. Standard
    logging still routes first (level gates, context filters), and the SDK
    batch processor owns transport, so the hot path never blocks.
    """

    def emit(self, record: logging.LogRecord) -> None:
        sdk_logger = _ensure_logger()
        if sdk_logger is None:
            return
        from opentelemetry._logs import LogRecord, SeverityNumber  # noqa: PLC0415

        attributes: dict[str, str] = {"log.logger": record.name}
        if record.exc_info and record.exc_info[1] is not None:
            attributes["exception.type"] = type(record.exc_info[1]).__name__
            attributes["exception.message"] = str(record.exc_info[1])
        now_ns = time.time_ns()
        otel_record = LogRecord(
            timestamp=int(record.created * 1e9),
            observed_timestamp=now_ns,
            severity_text=record.levelname,
            severity_number=SeverityNumber(
                _STDLIB_SEVERITY.get(record.levelno, _DEFAULT_SEVERITY)
            ),
            body=record.getMessage(),
            attributes=attributes,
        )
        try:
            sdk_logger.emit(otel_record)
        except Exception as exc:  # pragma: no cover - environment dependent
            logger.warning("[MONITOR] failed to bridge log record: %s", exc)


# -----------------------------------------------------------------------------
# Provider construction (lazy, mirrors emit.py's build-once state machine)
# -----------------------------------------------------------------------------
def _build_provider() -> tuple[Any, Any]:
    """Construct a LoggerProvider + base SDK Logger for the configured exporter.

    ``console`` (default) prints each finished batch to stdout via the SDK's
    ``ConsoleLogRecordExporter``; ``otlp`` sends through the HTTP OTLP logs
    exporter to ``OTEL_EXPORTER_OTLP_LOGS_ENDPOINT``. Batches drain on the
    SDK's own background thread, so producers never block on transport.
    """
    from opentelemetry.sdk._logs import LoggerProvider  # noqa: PLC0415
    from opentelemetry.sdk._logs.export import (  # noqa: PLC0415
        BatchLogRecordProcessor,
        ConsoleLogRecordExporter,
    )

    if os.environ.get("QI_MONITOR_EXPORTER", "console") == "otlp":
        from opentelemetry.exporter.otlp.proto.http._log_exporter import (  # noqa: PLC0415
            OTLPLogExporter,
        )

        exporter: Any = OTLPLogExporter()
    else:
        exporter = ConsoleLogRecordExporter()
    provider = LoggerProvider()
    # The batch processor's queue is bounded (``max_queue_size``) so an export
    # stall never grows memory unboundedly: when the queue is full the SDK drops
    # the oldest and records a dropped counter — fresh-over-stale, the same
    # overload contract the private sidecar queue enforces, so the producer
    # never blocks on a stuck exporter.
    provider.add_log_record_processor(
        BatchLogRecordProcessor(
            exporter,
            schedule_delay_millis=_EXPORT_INTERVAL_MS,
            max_queue_size=2048,
        )
    )
    return provider.get_logger("qi", "0.1.0"), provider


def _ensure_logger() -> Any | None:
    """The bridge's SDK Logger, building the provider lazily once; None if out."""
    if _state["sdk_logger"] is not None:
        return _state["sdk_logger"]
    if _state["missing"]:
        return None
    try:
        sdk_logger, provider = _build_provider()
        _state["sdk_logger"] = sdk_logger
        _state["provider"] = provider
    except Exception as exc:  # pragma: no cover - environment dependent
        _state["missing"] = True
        logger.warning(
            "[MONITOR] OpenTelemetry log bridge unavailable; log records stay "
            "local: %s",
            exc,
        )
        _state["sdk_logger"] = None
        _state["provider"] = None
    return _state["sdk_logger"]


# -----------------------------------------------------------------------------
# Public surface
# -----------------------------------------------------------------------------
def install(*loggers: logging.Logger) -> bool:
    """Bridge *loggers* to the OpenTelemetry logs lane; True when live.

    Attaches one ``_LogBridgeHandler`` to each given logger (idempotent by
    logger identity) so every ``logger.*`` call ships as an OTel log record in
    real time. The existing console/file handlers keep running — the bridge is
    additive. Returns False when the extra is absent; standard logging is then
    untouched and :func:`enabled` is False.
    """
    sdk_logger = _ensure_logger()
    if sdk_logger is None:
        return False
    bridge = _state["bridge"]
    if bridge is None:
        bridge = _LogBridgeHandler(level=_BRIDGE_LEVEL)
        _state["bridge"] = bridge
    for target in loggers:
        if isinstance(target, logging.Logger) and id(target) not in _BRIDGED:
            target.addHandler(bridge)
            _BRIDGED.add(id(target))
    return True


def emit(event: dict[str, Any]) -> None:
    """Record one structured producer row as an OTel log record, instantly.

    The event is the exact row the producer generated. The primitives an
    operator filters on (``kind`` / ``strategy`` / ``ts``) become log
    attributes; the full row is kept verbatim as the compact-JSON body so no
    decision data is lost. The batch processor owns transport — this call only
    builds the record and queues it, and a bridge failure never halts the
    trading path.
    """
    sdk_logger = _ensure_logger()
    if sdk_logger is None:
        return
    from opentelemetry._logs import LogRecord, SeverityNumber  # noqa: PLC0415

    attributes: dict[str, str] = {}
    for tag in ("kind", "strategy", "ts"):
        value = event.get(tag)
        if value is not None:
            attributes[tag] = str(value)
    now_ns = time.time_ns()
    otel_record = LogRecord(
        timestamp=now_ns,
        observed_timestamp=now_ns,
        severity_text="INFO",
        severity_number=SeverityNumber(_DEFAULT_SEVERITY),
        body=json.dumps(event, default=str, separators=(",", ":"), sort_keys=True),
        attributes=attributes or None,
    )
    try:
        sdk_logger.emit(otel_record)
    except Exception as exc:  # pragma: no cover - environment dependent
        logger.warning("[MONITOR] failed to emit log record: %s", exc)


def enabled() -> bool:
    """True when the OpenTelemetry logs lane is live (extra ``quant[otel]``)."""
    return _ensure_logger() is not None


def reset() -> None:
    """Clear module state so the bridge rebuilds on the next use (tests).

    Shuts the provider down first, which flushes and stops the batch-processor
    thread so a test process never leaks an exporter thread.
    """
    provider = _state["provider"]
    if provider is not None:
        with contextlib.suppress(Exception):
            provider.shutdown()
    _state["provider"] = None
    _state["sdk_logger"] = None
    _state["bridge"] = None
    _state["missing"] = False
    _BRIDGED.clear()


__all__ = ["LOG_ROW_KINDS", "emit", "enabled", "install", "reset"]
