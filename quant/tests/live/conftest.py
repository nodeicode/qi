"""
Shared pytest configuration for the live test suite.
"""

from __future__ import annotations

import contextlib
import logging
import sys
from unittest.mock import MagicMock

import pytest


@pytest.fixture(autouse=True)
def stub_alpaca(monkeypatch: pytest.MonkeyPatch):
    """Per-test stub of the alpaca SDK for the live suite.

    Replaces the old import-time ``sys.modules["alpaca*"] = mock`` blocks in
    individual test modules, which leaked into every other test in a merged
    (workspace) pytest session. Scoped to this suite via the fixture.
    """
    mock_alpaca = MagicMock(name="alpaca")
    for mod in (
        "alpaca",
        "alpaca.trading",
        "alpaca.trading.requests",
        "alpaca.trading.client",
        "alpaca.data",
        "alpaca.data.historical",
        "alpaca.data.requests",
        "alpaca.data.enums",
        "alpaca.data.timeframe",
    ):
        monkeypatch.setitem(sys.modules, mod, mock_alpaca)


def pytest_sessionfinish(session, exitstatus) -> None:
    """
    Drain all logging handlers before the interpreter exits.

    Handlers a test attached would otherwise fire while the interpreter is
    shutting down, after pytest has closed the I/O streams they write to,
    producing a spurious ``ValueError: I/O operation on closed file`` on
    stderr. Removing them here keeps a run's stderr clean.
    """
    all_loggers: list[logging.Logger] = [logging.getLogger()]
    for candidate in logging.Logger.manager.loggerDict.values():
        if isinstance(candidate, logging.Logger):
            all_loggers.append(candidate)

    for logger in all_loggers:
        for handler in logger.handlers[:]:
            with contextlib.suppress(Exception):
                handler.close()
            logger.removeHandler(handler)

    # Also stop any OpenTelemetry logs provider a test built directly, so its
    # background batch-export thread cannot outlive the session and fire on
    # closed I/O after pytest has returned.
    with contextlib.suppress(Exception):
        import quant.live.monitor.logs as monitor_logs

        monitor_logs.reset()
