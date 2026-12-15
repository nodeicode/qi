"""Unit tests for quant.live.monitor.logs — the OpenTelemetry logs bridge.

The logs bridge ships records to OpenTelemetry the instant they are produced:
structured rows through ``emit`` (the monitor consumer routing
``kind="decision"`` events) and stdlib log lines through ``install`` (a
handler attached to the trader/strategy loggers). When OpenTelemetry is
unavailable the module is a no-op, ``install()`` returns False, and
``enabled()`` is False.
"""

from __future__ import annotations

import logging

import pytest

import quant.live.monitor.logs as logs_mod


@pytest.fixture(autouse=True)
def _reset_logs_globals():
    """Ensure the logs bridge globals do not leak across tests."""
    logs_mod.reset()
    yield
    logs_mod.reset()


def _install_provider(monkeypatch):
    """Inject a provider backed by a synchronous in-memory exporter.

    The real provider drains on a background batch thread; tests swap in a
    ``SimpleLogRecordProcessor`` over ``InMemoryLogRecordExporter`` so each
    bridged record is observable immediately and no thread needs flushing.
    """
    from opentelemetry.sdk._logs import LoggerProvider
    from opentelemetry.sdk._logs.export import (
        InMemoryLogRecordExporter,
        SimpleLogRecordProcessor,
    )

    exporter = InMemoryLogRecordExporter()
    provider = LoggerProvider()
    provider.add_log_record_processor(SimpleLogRecordProcessor(exporter))
    sdk_logger = provider.get_logger("test", "0.0.1")
    monkeypatch.setattr(logs_mod, "_build_provider", lambda: (sdk_logger, provider))
    logs_mod.reset()
    return exporter


def _finished_rows(exporter) -> list:
    """The OTel log record payloads the exporter saw (flat).

    The in-memory exporter yields ``ReadableLogRecord`` wrappers; the actual
    record (body, attributes, severity) lives on their ``.log_record``.
    Flattening once here keeps the assertions below about the data only.
    """
    out = exporter.get_finished_logs()
    exporter.clear()
    return [row.log_record for row in out]


def test_log_row_kinds_cover_decision_and_fill() -> None:
    """The closed set routes both the decision record and the fill record to
    the logs lane (isolated as structured rows, never metric measurements)."""
    assert frozenset({"decision", "fill"}) == logs_mod.LOG_ROW_KINDS


def test_noop_without_opentelemetry(monkeypatch) -> None:
    """Without the otel extra, emit/install are no-ops and enabled() is False."""

    def _fail(*_args, **_kwargs):
        raise ImportError("opentelemetry not installed")

    monkeypatch.setattr(logs_mod, "_build_provider", _fail)
    logs_mod.emit({"kind": "decision", "now": "2026-01-01T00:00:00"})
    logs_mod.emit({"kind": "decision", "now": "2026-01-01T01:00:00"})
    assert logs_mod.install(logging.getLogger("quant.tests.noop")) is False
    assert logs_mod.enabled() is False


def test_structured_emit_records_body_and_attributes(monkeypatch) -> None:
    """``emit`` produces one log record: filtering attributes + full-JSON body."""
    exporter = _install_provider(monkeypatch)
    event = {
        "kind": "decision",
        "strategy": "example_equity",
        "ts": "2026-01-01T00:00:00+00:00",
        "now": "2026-01-01T00:00:00",
        "decisions": [],
        "fills": [],
    }
    logs_mod.emit(event)
    rows = _finished_rows(exporter)
    assert len(rows) == 1
    record = rows[0]
    assert record.body.startswith('{"decisions":[]')
    assert record.attributes["kind"] == "decision"
    assert record.attributes["strategy"] == "example_equity"
    assert record.attributes["ts"] == "2026-01-01T00:00:00+00:00"


def test_install_bridges_stdlib_logging(monkeypatch) -> None:
    """``install`` attaches a handler so a ``logger.info`` ships immediately."""
    exporter = _install_provider(monkeypatch)
    target = logging.getLogger("quant.tests.bridge")
    target.setLevel(logging.DEBUG)
    assert logs_mod.install(target) is True
    # install attached the shared bridge handler exactly once
    bridge = logs_mod._state["bridge"]
    assert [h for h in target.handlers if h is bridge] == [bridge]
    target.info("hello bridge")
    rows = _finished_rows(exporter)
    assert len(rows) == 1
    assert rows[0].body == "hello bridge"
    assert rows[0].attributes["log.logger"] == "quant.tests.bridge"
    assert rows[0].severity_number.value == 9  # INFO


def test_install_is_idempotent(monkeypatch) -> None:
    """Re-installing on the same logger never duplicates the handler."""
    _install_provider(monkeypatch)
    target = logging.getLogger("quant.tests.bridge_again")
    assert logs_mod.install(target) is True
    first = list(target.handlers)
    assert logs_mod.install(target) is True
    assert target.handlers == first


def test_bridge_respects_severity_gate(monkeypatch) -> None:
    """Records below the bridge level never reach the OTel lane."""
    exporter = _install_provider(monkeypatch)
    target = logging.getLogger("quant.tests.bridge_gate")
    target.setLevel(logging.DEBUG)
    logs_mod.install(target)
    target.debug("below the gate")
    target.info("at the gate")
    rows = _finished_rows(exporter)
    assert [r.body for r in rows] == ["at the gate"]


def test_reset_shuts_provider_down(monkeypatch) -> None:
    """``reset`` clears state and stops the provider (no leaked threads)."""
    _install_provider(monkeypatch)
    assert logs_mod.enabled() is True  # force the lazy provider to build
    provider = logs_mod._state["provider"]
    assert provider is not None
    logs_mod.reset()
    assert logs_mod._state["provider"] is None
    assert logs_mod._state["sdk_logger"] is None
    assert logs_mod._state["bridge"] is None
