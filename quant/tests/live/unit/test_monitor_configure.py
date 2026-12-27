"""One telemetry configuration for metrics, logs and traces.

``configure_telemetry`` is the single switch: it resolves the exporter once,
builds one ``Resource`` for the meter, logger and tracer providers, and derives
one endpoint per signal from a single base URL. Guards: the same base endpoint
reaches all three exporters with the same ``service.name`` from the resource;
with no endpoint and no explicit exporter nothing is exported and stdout is
untouched (there is no implicit ``console`` default); an explicit ``none`` or
``QI_MONITOR_EXPORTER=none`` is a hard off switch.
"""

from __future__ import annotations

from typing import Any

import pytest

import quant.live.monitor as monitor_mod
import quant.live.monitor.emit as emit_lane
import quant.live.monitor.logs as logs_lane
from quant.live.monitor import configure_telemetry

_BASE = "http://127.0.0.1:4318"


@pytest.fixture(autouse=True)
def _clean_lanes(monkeypatch: pytest.MonkeyPatch):
    """Start each test unconfigured, with no ambient telemetry environment."""
    for name in (
        "QI_MONITOR_EXPORTER",
        "OTEL_EXPORTER_OTLP_ENDPOINT",
        "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
        "OTEL_SERVICE_NAME",
    ):
        monkeypatch.delenv(name, raising=False)
    monitor_mod._shutdown()
    emit_lane.reset()
    logs_lane.reset()
    yield
    monitor_mod._shutdown()
    emit_lane.reset()
    logs_lane.reset()


def _provider_resources() -> list[Any]:
    """The ``Resource`` each built provider carries, in build order.

    The MeterProvider exposes its resource through its SDK config; the tracer
    and logger providers expose it directly.
    """
    resources: list[Any] = []
    for provider in monitor_mod._state["providers"]:
        if hasattr(provider, "_sdk_config"):
            resources.append(provider._sdk_config.resource)
        else:
            resources.append(provider.resource)
    return resources


def test_one_base_endpoint_reaches_all_three_signals() -> None:
    """Metrics, logs and traces share the base URL and the one Resource."""
    sink = configure_telemetry(
        exporter="otlp",
        endpoint=_BASE,
        service_name="qi-test",
        environment="staging",
    )

    assert sink is emit_lane.emit
    exporters = monitor_mod._state["exporters"]
    assert exporters["metrics"]._endpoint == f"{_BASE}/v1/metrics"
    assert exporters["logs"]._endpoint == f"{_BASE}/v1/logs"
    assert exporters["traces"]._endpoint == f"{_BASE}/v1/traces"

    # The tracer lane is handed the configured tracer, so span rows route.
    assert emit_lane._state["tracer"] is not None

    resource = monitor_mod._state["resource"]
    assert resource.attributes["service.name"] == "qi-test"
    assert resource.attributes["deployment.environment"] == "staging"
    # One Resource object, passed to every provider — not three lookalikes.
    assert _provider_resources() == [resource, resource, resource]


def test_no_endpoint_configures_nothing() -> None:
    """No endpoint and no explicit exporter exports nothing at all."""
    assert configure_telemetry() is None
    assert emit_lane.enabled() is False
    assert logs_lane.enabled() is False
    assert monitor_mod._state["providers"] == ()
    assert monitor_mod._state["exporters"] == {}


def test_no_console_default_keeps_stdout_clean(capsys: pytest.CaptureFixture) -> None:
    """The unconfigured default never writes a batch to stdout (log stream)."""
    configure_telemetry()
    emit_lane.emit({"kind": "decide", "strategy": "example_equity", "decide_ns": 5})
    logs_lane.emit({"kind": "decision", "strategy": "example_equity"})
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err == ""


def test_ambient_otlp_endpoint_selects_otlp(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``OTEL_EXPORTER_OTLP_ENDPOINT`` alone is enough to turn telemetry on."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://env-collector:4318")

    assert configure_telemetry(service_name="qi-test") is not None
    exporters = monitor_mod._state["exporters"]
    assert exporters["metrics"]._endpoint == "http://env-collector:4318/v1/metrics"
    assert exporters["logs"]._endpoint == "http://env-collector:4318/v1/logs"
    assert exporters["traces"]._endpoint == "http://env-collector:4318/v1/traces"


def test_per_signal_endpoint_override_wins_over_the_base(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A per-signal variable overrides only its own signal's derived path."""
    monkeypatch.setenv(
        "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT", "http://logs-only:4318/v1/logs"
    )

    configure_telemetry(exporter="otlp", endpoint=_BASE)
    exporters = monitor_mod._state["exporters"]
    assert exporters["metrics"]._endpoint == f"{_BASE}/v1/metrics"
    assert exporters["logs"]._endpoint == "http://logs-only:4318/v1/logs"
    assert exporters["traces"]._endpoint == f"{_BASE}/v1/traces"


def test_monitor_exporter_none_is_a_hard_off_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``QI_MONITOR_EXPORTER=none`` wins over an ambient OTLP endpoint."""
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", _BASE)
    monkeypatch.setenv("QI_MONITOR_EXPORTER", "none")

    assert configure_telemetry() is None
    assert monitor_mod._state["providers"] == ()


def test_unknown_exporter_is_rejected() -> None:
    """A typo in the single switch fails loudly instead of silently disabling."""
    with pytest.raises(ValueError, match="unknown telemetry exporter"):
        configure_telemetry(exporter="otlpp")


def test_disabled_signal_builds_no_provider_for_it() -> None:
    """Per-signal switches decide which exporters are built."""
    configure_telemetry(exporter="otlp", endpoint=_BASE, logs=False, metrics=False)
    assert set(monitor_mod._state["exporters"]) == {"traces"}
    assert len(monitor_mod._state["providers"]) == 1
