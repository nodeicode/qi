"""Telemetry lane — the OpenTelemetry-backed emit hot path.

``quant.monitor.emit`` records ``Span`` rows as OpenTelemetry histograms
and spans, and ``quant.monitor.logs`` ships structured records (a
strategy's per-frame ``decision`` rows) plus bridged stdlib log lines as
OpenTelemetry log records. The OpenTelemetry API and SDK are base
dependencies, so both lanes are present in every install; only network
*export* is optional (the ``quant[otel]`` extra's OTLP HTTP exporter), and an
install stripped of the SDK leaves every lane a no-op. Derived monitors
(drift, reconciliation, dashboards) build on top of the rows they export.
Import from submodules to avoid shadowing the modules' names (a documented
re-export):

    from quant.monitor.emit import emit
    from quant.monitor.logs import install, emit as emit_log

One call configures all three signals — :func:`configure_telemetry`. It
resolves the exporter **once**, builds **one** ``Resource`` and hands it to
the meter, logger and tracer providers, and derives **one** endpoint per
signal from a single base URL, so metrics, logs and spans cannot disagree
about where they go or who they are. It never defaults to ``console``: a
production process that configures nothing exports nothing (and leaves stdout
to the log stream it belongs to).
"""

from __future__ import annotations

import contextlib
import logging
import os
from collections.abc import Sequence
from typing import Any

from quant.observability import MonitorEmit

logger = logging.getLogger(__name__)

# The single exporter switch's accepted values.
_EXPORTERS = ("otlp", "console", "none")

# The signals the SDK takes a separate endpoint variable for.
_SIGNALS = ("metrics", "logs", "traces")

# How long the SDK waits before exporting a queued batch (ms). Metrics are
# dashboard series and can wait; log and span batches stay short so a bar-driven
# run still reads near-real-time.
_METRIC_EXPORT_INTERVAL_MS = 15_000
_RECORD_EXPORT_INTERVAL_MS = 1_000

# Bound on the log lane's batch queue: an export stall drops the oldest records
# instead of growing memory, so the producer never blocks on a stuck exporter.
_LOG_QUEUE_SIZE = 2048

# The lanes built by the last ``configure_telemetry`` call. Kept so a
# reconfiguration (or a test) can shut the previous providers down and so the
# resolved exporter/resource are inspectable after the fact.
_state: dict[str, Any] = {
    "sink": None,  # the emit callable handed to callers
    "resource": None,  # the one Resource all three providers were built with
    "exporters": {},  # signal name -> the exporter that leaves the process
    "providers": (),  # the providers that own the export threads
}


def _resolve_exporter(exporter: str | None) -> str:
    """Resolve the process' single exporter, once.

    Order: the argument, ``QI_MONITOR_EXPORTER``, then ``otlp`` when an
    ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, else ``none``. ``console`` is
    written to stdout, which in a live run is the log stream, so it is only
    ever reached by an explicit request — there is no implicit fallback to it.
    """
    resolved = exporter or os.environ.get("QI_MONITOR_EXPORTER") or ""
    resolved = resolved.strip().lower()
    if not resolved:
        return "otlp" if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") else "none"
    if resolved not in _EXPORTERS:
        raise ValueError(
            f"unknown telemetry exporter {resolved!r}; expected one of {_EXPORTERS}"
        )
    return resolved


def _signal_endpoints(base: str | None) -> dict[str, str | None]:
    """One endpoint per signal, derived from the single base URL.

    The OTLP HTTP exporters take a *per-signal* endpoint variable verbatim
    (they never append the signal path themselves), so the path is derived here:
    ``{base}/v1/{signal}`` — one collector receives all three signals. An
    explicit ``OTEL_EXPORTER_OTLP_<SIGNAL>_ENDPOINT`` overrides its own signal.
    """
    endpoints: dict[str, str | None] = {}
    for signal in _SIGNALS:
        override = os.environ.get(f"OTEL_EXPORTER_OTLP_{signal.upper()}_ENDPOINT")
        if override:
            endpoints[signal] = override
        elif base:
            endpoints[signal] = f"{base.rstrip('/')}/v1/{signal}"
        else:
            endpoints[signal] = None
    return endpoints


def _build_resource(
    service_name: str | None,
    environment: str | None,
    attributes: dict[str, str] | None,
) -> Any:
    """The one ``Resource`` every lane is built with.

    Identity is a constructor argument, not an environment race: a host that
    configures telemetry after constructing its objects still exports a real
    ``service.name`` instead of the SDK's ``unknown_service``. An explicit
    ``OTEL_SERVICE_NAME`` is honoured when the caller names no service, and
    caller *attributes* win over everything.
    """
    from opentelemetry.sdk.resources import Resource  # noqa: PLC0415

    attrs: dict[str, str] = {
        "service.name": service_name or os.environ.get("OTEL_SERVICE_NAME") or "qi"
    }
    if environment:
        attrs["deployment.environment"] = environment
    for key, value in (attributes or {}).items():
        attrs[str(key)] = str(value)
    return Resource.create(attrs)


def _build_metrics(
    resource: Any, exporter: str, endpoint: str | None
) -> tuple[Any, Any, Any]:
    """(meter, provider, exporter) for the metrics lane, built on *resource*."""
    from opentelemetry.sdk.metrics import MeterProvider  # noqa: PLC0415
    from opentelemetry.sdk.metrics.export import (  # noqa: PLC0415
        ConsoleMetricExporter,
        PeriodicExportingMetricReader,
    )

    if exporter == "console":
        metric_exporter: Any = ConsoleMetricExporter()
    else:
        from opentelemetry.exporter.otlp.proto.http.metric_exporter import (  # noqa: PLC0415
            OTLPMetricExporter,
        )

        metric_exporter = OTLPMetricExporter(endpoint=endpoint)
    reader = PeriodicExportingMetricReader(
        metric_exporter, export_interval_millis=_METRIC_EXPORT_INTERVAL_MS
    )
    provider = MeterProvider(metric_readers=[reader], resource=resource)
    return provider.get_meter("qi", "0.1.0"), provider, metric_exporter


def _build_traces(
    resource: Any, exporter: str, endpoint: str | None
) -> tuple[Any, Any, Any]:
    """(tracer, provider, exporter) for the traces lane, built on *resource*."""
    from opentelemetry.sdk.trace import TracerProvider  # noqa: PLC0415
    from opentelemetry.sdk.trace.export import (  # noqa: PLC0415
        BatchSpanProcessor,
        ConsoleSpanExporter,
    )

    if exporter == "console":
        span_exporter: Any = ConsoleSpanExporter()
    else:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import (  # noqa: PLC0415
            OTLPSpanExporter,
        )

        span_exporter = OTLPSpanExporter(endpoint=endpoint)
    provider = TracerProvider(resource=resource)
    provider.add_span_processor(
        BatchSpanProcessor(
            span_exporter, schedule_delay_millis=_RECORD_EXPORT_INTERVAL_MS
        )
    )
    return provider.get_tracer("qi", "0.1.0"), provider, span_exporter


def _build_logs(resource: Any, exporter: str, endpoint: str | None) -> tuple[Any, Any]:
    """(provider, exporter) for the logs lane, built on *resource*."""
    from opentelemetry.sdk._logs import LoggerProvider  # noqa: PLC0415
    from opentelemetry.sdk._logs.export import (  # noqa: PLC0415
        BatchLogRecordProcessor,
        ConsoleLogRecordExporter,
    )

    if exporter == "console":
        log_exporter: Any = ConsoleLogRecordExporter()
    else:
        from opentelemetry.exporter.otlp.proto.http._log_exporter import (  # noqa: PLC0415
            OTLPLogExporter,
        )

        log_exporter = OTLPLogExporter(endpoint=endpoint)
    provider = LoggerProvider(resource=resource)
    provider.add_log_record_processor(
        BatchLogRecordProcessor(
            log_exporter,
            schedule_delay_millis=_RECORD_EXPORT_INTERVAL_MS,
            max_queue_size=_LOG_QUEUE_SIZE,
        )
    )
    return provider, log_exporter


def _shutdown() -> None:
    """Flush and stop the providers a previous configuration built."""
    for provider in _state["providers"]:
        with contextlib.suppress(Exception):
            provider.shutdown()
    _state["sink"] = None
    _state["resource"] = None
    _state["exporters"] = {}
    _state["providers"] = ()


def configure_telemetry(
    *,
    exporter: str | None = None,
    endpoint: str | None = None,
    service_name: str | None = None,
    environment: str | None = None,
    attributes: dict[str, str] | None = None,
    traces: bool = True,
    logs: bool = True,
    metrics: bool = True,
    loggers: Sequence[logging.Logger] = (),
) -> MonitorEmit | None:
    """Configure metrics, logs and traces in one call; return the emit callable.

    *exporter* is resolved once — argument, ``QI_MONITOR_EXPORTER``, ``otlp``
    when ``OTEL_EXPORTER_OTLP_ENDPOINT`` is set, else ``none`` — and the same
    resolved value feeds all three signals, so they can never leave by
    different routes.

    *endpoint* is one base URL (default ``OTEL_EXPORTER_OTLP_ENDPOINT``); each
    signal's exporter gets ``{endpoint}/v1/{metrics,logs,traces}`` unless
    ``OTEL_EXPORTER_OTLP_<SIGNAL>_ENDPOINT`` overrides that signal.

    *service_name*, *environment* and *attributes* form the single ``Resource``
    the meter, logger and tracer providers are all built with.

    *traces* / *logs* / *metrics* switch individual signals off. *loggers* are
    bridged to the logs lane (additive: their console/file handlers keep
    running) when that lane is live.

    Returns the emit callable, or ``None`` when no signal is enabled or the
    OpenTelemetry SDK cannot be imported — callers already treat ``None`` as
    "no telemetry", so an emit hook that is off costs one ``is None`` check.
    Calling it again replaces the previous configuration, shutting the old
    providers (and their export threads) down first.
    """
    from quant.monitor import emit as emit_lane  # noqa: PLC0415
    from quant.monitor import logs as logs_lane  # noqa: PLC0415

    resolved = _resolve_exporter(exporter)
    _shutdown()
    emit_lane.reset()
    logs_lane.reset()
    if resolved == "none":
        return None

    try:
        resource = _build_resource(service_name, environment, attributes)
        endpoints = _signal_endpoints(
            endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
        )
        providers: list[Any] = []
        exporters: dict[str, Any] = {}
        meter = tracer = log_provider = None
        if metrics:
            meter, metric_provider, metric_exporter = _build_metrics(
                resource, resolved, endpoints["metrics"]
            )
            providers.append(metric_provider)
            exporters["metrics"] = metric_exporter
        if traces:
            tracer, trace_provider, span_exporter = _build_traces(
                resource, resolved, endpoints["traces"]
            )
            providers.append(trace_provider)
            exporters["traces"] = span_exporter
        if logs:
            log_provider, log_exporter = _build_logs(
                resource, resolved, endpoints["logs"]
            )
            providers.append(log_provider)
            exporters["logs"] = log_exporter
    except ImportError as exc:
        logger.warning(
            "[MONITOR] the OpenTelemetry SDK is not installed; telemetry is a "
            "no-op: %s",
            exc,
        )
        _shutdown()
        emit_lane.reset()
        logs_lane.reset()
        return None

    emit_lane.configure(meter=meter, tracer=tracer)
    logs_lane.configure(log_provider)
    if loggers and log_provider is not None:
        logs_lane.install(*loggers)
    _state["resource"] = resource
    _state["exporters"] = exporters
    _state["providers"] = tuple(providers)
    sink: MonitorEmit | None = emit_lane.emit if any((metrics, traces, logs)) else None
    _state["sink"] = sink
    return sink


__all__ = ["configure_telemetry"]
