"""
Tests for python/utils.py

No network calls — TradingClient is fully mocked.

Covers:
  - load_state: missing file, valid JSON, malformed JSON
  - save_state: atomic write (no .tmp remains), round-trip, overwrites
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Stub Alpaca before any import that transitively loads alpaca modules.
# ---------------------------------------------------------------------------
# N.B. alpaca is stubbed per-test by the autouse fixture in tests/live/conftest.py.
# ---------------------------------------------------------------------------
# Imports under test
# ---------------------------------------------------------------------------
import datetime
import json
import logging
import os
import sys
import threading
import time
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import pytest

from quant.live.utils import (
    load_state,
    save_state,
    setup_logging,
)

_logger = logging.getLogger("test_utils")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_client(equity: str = "100000.0") -> MagicMock:
    """Return a mock TradingClient whose get_account() yields a fake account."""
    account = MagicMock()
    account.equity = equity
    client = MagicMock()
    client.get_account.return_value = account
    return client


class TestStatePersistence:
    def test_load_state_missing_file_returns_empty_dict(self) -> None:
        result = load_state("/no/such/file.json", _logger)

        assert result == {}

    def test_save_then_load_roundtrip(self, tmp_path: Path) -> None:
        state_file = str(tmp_path / "state.json")
        lock = threading.RLock()
        state: dict = {"positions": [{"Ticker": "SPY", "Qty": 10}]}

        save_state(state_file, state, lock, _logger)
        loaded = load_state(state_file, _logger)

        assert loaded["positions"][0]["Ticker"] == "SPY"
        assert loaded["positions"][0]["Qty"] == 10

    def test_save_state_no_tmp_file_remains(self, tmp_path: Path) -> None:
        state_file = str(tmp_path / "state.json")
        lock = threading.RLock()

        save_state(state_file, {"key": "value"}, lock, _logger)

        assert os.path.exists(state_file)
        assert not os.path.exists(f"{state_file}.tmp")

    def test_load_state_malformed_json_returns_empty_dict(self, tmp_path: Path) -> None:
        f = tmp_path / "state.json"
        f.write_text("{bad json}")
        result = load_state(str(f), _logger)

        assert result == {}

    def test_save_state_overwrites_existing(self, tmp_path: Path) -> None:
        state_file = str(tmp_path / "state.json")
        lock = threading.RLock()

        save_state(state_file, {"v": 1}, lock, _logger)
        save_state(state_file, {"v": 2}, lock, _logger)
        loaded = load_state(state_file, _logger)

        assert loaded["v"] == 2

    def test_save_state_nested_structures(self, tmp_path: Path) -> None:
        state_file = str(tmp_path / "state.json")
        lock = threading.RLock()
        state: dict = {
            "positions": {"SPY": {"Qty": 5, "EntryPrice": 450.0}},
            "day_trade_count": 3,
        }

        save_state(state_file, state, lock, _logger)
        loaded = load_state(state_file, _logger)

        assert loaded["positions"]["SPY"]["EntryPrice"] == 450.0
        assert loaded["day_trade_count"] == 3


class TestSetupLogging:
    """Verify that setup_logging routes logs from every relevant namespace
    to the log file and console handler.

    Covers:
      - quant.strategies.* WARNING / INFO / ERROR → log file
      - quant.core.* WARNING → log file
      - UnifiedTrader INFO → log file
      - quant.strategies propagate=False → exactly one copy per message
      - LOG_LEVEL=WARNING drops INFO from quant.strategies
      - LOG_LEVEL=WARNING keeps WARNING from quant.strategies
    """

    @pytest.fixture(autouse=True)
    def _cleanup_loggers(self) -> None:  # type: ignore[override]
        """Remove all handlers added by setup_logging after each test.

        ``sh`` / ``fh`` are shared between ``UnifiedTrader`` and
        ``quant.strategies``, so we track by ``id`` to avoid closing the
        same handler object twice.
        """
        yield
        seen: set[int] = set()
        for name in ("UnifiedTrader", "quant.core", "quant.strategies"):
            lg = logging.getLogger(name)
            for h in lg.handlers[:]:
                if id(h) not in seen:
                    seen.add(id(h))
                    h.close()
                lg.removeHandler(h)
            lg.propagate = True

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _flush(logger_name: str) -> None:
        """Flush all handlers reachable from *logger_name*."""
        lg = logging.getLogger(logger_name)
        for h in lg.handlers:
            h.flush()

    # ------------------------------------------------------------------
    # quant.strategies.*
    # ------------------------------------------------------------------

    def test_strategy_warning_reaches_log_file(self, tmp_path: Path) -> None:
        log_file = tmp_path / "trader.log"
        setup_logging(log_file=str(log_file))

        logging.getLogger("quant.strategies.quant_range.strategy").warning(
            "strat-warn-msg"
        )
        self._flush("quant.strategies")

        assert "strat-warn-msg" in log_file.read_text()

    def test_strategy_error_reaches_log_file(self, tmp_path: Path) -> None:
        log_file = tmp_path / "trader.log"
        setup_logging(log_file=str(log_file))

        logging.getLogger("quant.strategies.quant_range.strategy").error(
            "strat-err-msg"
        )
        self._flush("quant.strategies")

        assert "strat-err-msg" in log_file.read_text()

    def test_strategy_logger_name_preserved_in_output(self, tmp_path: Path) -> None:
        """The logger name (not a remapped alias) should appear in the line."""
        log_file = tmp_path / "trader.log"
        setup_logging(log_file=str(log_file))

        logging.getLogger("quant.strategies.quant_range.strategy").warning("name-check")
        self._flush("quant.strategies")

        content = log_file.read_text()
        assert "quant.strategies.quant_range.strategy" in content

    # ------------------------------------------------------------------
    # quant.core.*
    # ------------------------------------------------------------------

    def test_engine_warning_reaches_log_file(self, tmp_path: Path) -> None:
        log_file = tmp_path / "trader.log"
        setup_logging(log_file=str(log_file))

        logging.getLogger("quant.core.engine").warning("engine-warn-msg")
        self._flush("quant.core")

        assert "engine-warn-msg" in log_file.read_text()

    # ------------------------------------------------------------------
    # UnifiedTrader
    # ------------------------------------------------------------------

    def test_unified_trader_info_reaches_log_file(self, tmp_path: Path) -> None:
        log_file = tmp_path / "trader.log"
        lgr = setup_logging(log_file=str(log_file))

        lgr.info("trader-info-msg")
        self._flush("UnifiedTrader")

        assert "trader-info-msg" in log_file.read_text()

    # ------------------------------------------------------------------
    # Propagation / deduplication
    # ------------------------------------------------------------------

    def test_strategy_propagate_false_no_double_logging(self, tmp_path: Path) -> None:
        """propagate=False on quant.strategies means each message appears
        exactly once in the file, not twice (once via strat handler, once
        via root)."""
        log_file = tmp_path / "trader.log"
        setup_logging(log_file=str(log_file))

        msg = "unique-no-dup-msg"
        logging.getLogger("quant.strategies.any").warning(msg)
        self._flush("quant.strategies")

        assert log_file.read_text().count(msg) == 1

    def test_strategy_propagate_is_false(self, tmp_path: Path) -> None:
        """After setup_logging the quant.strategies logger has propagate=False."""
        setup_logging(log_file=str(tmp_path / "trader.log"))

        assert logging.getLogger("quant.strategies").propagate is False

    def test_engine_propagate_is_false(self, tmp_path: Path) -> None:
        """After setup_logging the quant.core logger has propagate=False."""
        setup_logging(log_file=str(tmp_path / "trader.log"))

        assert logging.getLogger("quant.core").propagate is False

    # ------------------------------------------------------------------
    # LOG_LEVEL env var
    # ------------------------------------------------------------------

    def test_warning_log_level_drops_info_from_strategies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "WARNING")
        log_file = tmp_path / "trader.log"
        setup_logging(log_file=str(log_file))

        logging.getLogger("quant.strategies.quant_range.strategy").info(
            "should-be-dropped"
        )
        self._flush("quant.strategies")

        assert "should-be-dropped" not in log_file.read_text()

    def test_warning_log_level_keeps_warnings_from_strategies(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("LOG_LEVEL", "WARNING")
        log_file = tmp_path / "trader.log"
        setup_logging(log_file=str(log_file))

        logging.getLogger("quant.strategies.quant_range.strategy").warning(
            "should-appear"
        )
        self._flush("quant.strategies")

        assert "should-appear" in log_file.read_text()
