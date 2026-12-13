"""Pinned cadence classification + the run-path session gate.

The strategy-owned run gates intraday decision frames on the venue's session
calendar and never gates daily-or-longer frames (a daily bar represents its
whole trading session). The classifier behind that gate is one canonical leaf
predicate — ``quant.utils.time.is_daily_cadence`` — shared by the strategy run,
the data-handler timestamp boundary (``data/_times``) and the daily entry/close
clock math in ``utils.time``.

These tests pin every cadence's classification through that single predicate
and the gate behavior end-to-end: an intraday frame outside session hours
produces no decisions while a daily frame still decides.
"""

from __future__ import annotations

from typing import Any, ClassVar

import pandas as pd
import pytest

from quant.data import Feed
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.strategies.base import Strategy
from quant.utils.strategy_config import BaseStrategyConfig
from quant.utils.time import DAILY_CADENCES, is_daily_cadence

_SPY = EquityInstrument(symbol="SPY", venue="backtest")

# The cadences the session gate classifies, split by expected behavior.
_INTRADAY_CADENCES = ("1m", "5m", "15m", "30m", "60m")
_DAILY_CADENCES = ("1d", "1wk", "1mo")

_OUTSIDE_SESSION = pd.Timestamp("2024-01-02 22:00:00")
_INSIDE_SESSION = pd.Timestamp("2024-01-02 15:00:00")


# ── canonical classification ─────────────────────────────────────────────────


def test_daily_cadences_are_exactly_the_canonical_set() -> None:
    """The allow-list is exactly ``1d`` / ``1wk`` / ``1mo`` — no more, no less.

    A suffix-based guess would read every minute bar (``1m``..``60m`` end in
    ``m`` as if month) as daily and weekly/monthly bars as intraday; the
    explicit set keeps each cadence's gating truthful.
    """
    assert set(DAILY_CADENCES) == {"1d", "1wk", "1mo"}
    for cadence in _DAILY_CADENCES:
        assert cadence in DAILY_CADENCES
    for cadence in _INTRADAY_CADENCES:
        assert cadence not in DAILY_CADENCES


@pytest.mark.parametrize("cadence", _INTRADAY_CADENCES)
def test_minute_cadences_classify_intraday(cadence: str) -> None:
    """``1m``/``5m``/``15m``/``30m``/``60m`` are intraday (session-gated)."""
    assert is_daily_cadence(cadence) is False


@pytest.mark.parametrize("cadence", _DAILY_CADENCES)
def test_daily_cadences_classify_daily(cadence: str) -> None:
    """``1d``/``1wk``/``1mo`` are daily-or-longer (never session-gated)."""
    assert is_daily_cadence(cadence) is True


# ── run-path gate (intraday vs daily outside session hours) ──────────────────


class _DecideStrategy(Strategy):
    """Always decides one BUY; the frame cadence comes from the test driver."""

    name = "cadence_gate_strategy"
    venue = "backtest"

    def fetch(self, now, venue) -> None:
        # Data entry: publish the just-closed window per declared feed (bar
        # alignment via ``next_closed`` is the strategy's cadence choice).
        data_source = getattr(venue, "data_source", None)
        for feed in self.feeds:
            boundary = self.next_closed(feed, now)
            if boundary is None:
                continue
            get_data = getattr(data_source, "get_data", None)
            if get_data is None:
                continue
            start = boundary - pd.Timedelta(days=100)
            window = get_data(feed, start, boundary)
            self.publish(feed, window, now=now)
            self.advance_closed(feed, boundary)

    def decide(self, data, portfolio) -> list[Any]:
        return [make_order(_SPY, "BUY", 1, strategy=self.name)]


def _gate_config(cadences: list[str]) -> BaseStrategyConfig:
    """A valid framework config declaring the *cadences* as feeds."""
    return BaseStrategyConfig(
        PRE_LOAD_DAYS=5,
        INITIAL_CAPITAL=100_000.0,
        MAX_CONCURRENT_POSITIONS=1,
        STOP_LOSS_PERCENT=0.05,
        TAKE_PROFIT_PERCENT=-1.0,
        USE_TRAIL_LOSS=False,
        MAX_HOLDING_MINUTES=60 * 24 * 30,
        MIN_SIGNAL_CONFIDENCE=0.0,
        BASE_SLIPPAGE_FACTOR=0.0,
        instruments=[_SPY],
        feeds=[Feed(symbol="SPY", venue="backtest", cadence=c) for c in cadences],
        venue="backtest",
    )


def _frame() -> pd.DataFrame:
    """One settled bar the run dispatches against (canonical OHLCV shape)."""
    return pd.DataFrame(
        {
            "Open": [100.0],
            "High": [101.0],
            "Low": [99.0],
            "Close": [100.5],
            "Volume": [1000],
        },
        index=pd.DatetimeIndex(["2024-01-02 14:00"]),
    )


def _gated_venue(is_open: bool) -> tuple[Any, list[Any]]:
    """A venue whose ``is_open_at`` answers the injected boolean.

    The spy execution client records every order the run submits; the bars
    handler is wired as the venue data source. ``id`` is a plain string (the
    run never resolves the venue by id on the decision path).
    """
    submitted: list[Any] = []

    class _SpyClient:
        def submit(self, order, *, now=None, cadence=None):
            del now, cadence
            submitted.append(order)
            return None

    class _Venue:
        id = "fake"
        _open = is_open

        def __init__(self) -> None:
            self.data_source = _BarsHandler()
            self.execution_client = _SpyClient()

        def is_open_at(self, now) -> bool:
            del now
            return self._open

    return _Venue(), submitted


class _BarsHandler:
    """Serves one closed bar frame per feed (never fetched empty)."""

    def get_data(self, feed, start, end, use_cache=True, adjustment=None):
        del feed, start, end, use_cache, adjustment
        return _frame()


def _dispatch(cadence: str, now: pd.Timestamp, is_open: bool):
    """Drive one *cadence* frame through the run path at *now*; capture orders."""
    strategy = _DecideStrategy(_gate_config([cadence]))
    venue, submitted = _gated_venue(is_open)
    record = strategy.run_tick(strategy.feeds[0], _frame(), now=now, venue=venue)
    return strategy, venue, submitted, record


@pytest.mark.parametrize("cadence", _INTRADAY_CADENCES)
def test_intraday_frame_outside_session_hours_produces_no_decisions(
    cadence: str,
) -> None:
    """A minute cadence at a closed venue is gated: no decide, no record."""
    _, _, submitted, record = _dispatch(cadence, _OUTSIDE_SESSION, is_open=False)
    assert submitted == []
    assert record is None


@pytest.mark.parametrize("cadence", _DAILY_CADENCES)
def test_daily_frame_outside_session_hours_still_decides(cadence: str) -> None:
    """A daily-or-longer cadence ignores the intraday session gate."""
    _, _, submitted, record = _dispatch(cadence, _OUTSIDE_SESSION, is_open=False)
    assert len(submitted) == 1
    assert record is not None


def test_intraday_frame_inside_session_hours_decides() -> None:
    """Control: the gate must not starve a minute cadence during session."""
    _, _, submitted, record = _dispatch("1m", _INSIDE_SESSION, is_open=True)
    assert len(submitted) == 1
    assert record is not None


def test_mixed_cadence_closed_venue_still_serves_daily_frame() -> None:
    """A closed venue gates only the intraday feed, not the daily one.

    With a strategy carrying both a 1h and a 1d feed, a closed-venue dispatch
    of the 1h frame produces nothing while the daily frame still decides —
    the semi-daily gate never takes the daily bar down with it.
    """
    aapl = EquityInstrument(symbol="AAPL", venue="backtest")
    strategy = _DecideStrategy(_gate_config(["1h", "1d"]))
    venue, submitted = _gated_venue(is_open=False)
    now = pd.Timestamp("2024-01-02 13:00")

    intraday_record = strategy.run_tick(
        strategy.feeds[0], _frame(), now=now, venue=venue
    )
    daily_record = strategy.run_tick(strategy.feeds[1], _frame(), now=now, venue=venue)

    # The intraday gate applies to the 1h only; the daily frame still decides.
    assert intraday_record is None
    assert daily_record is not None
    assert len(submitted) == 1
    assert aapl is not None  # declared alongside SPY in the config surface
