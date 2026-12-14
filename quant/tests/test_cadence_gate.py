"""Pinned cadence classification + the per-frame session-hours gate.

The strategy run gates intraday frames on the venue's session calendar and
never gates daily-or-longer frames (a daily bar represents its whole trading
session). The classifier behind that gate is one canonical leaf predicate —
``quant.utils.time.is_daily_cadence`` — shared by the run gate, the
data-handler timestamp boundary (``data/_times.to_naive_index`` /
``assert_canonical_index``) and the daily entry/close clock math in
``utils.time``.

These tests pin every cadence's classification through that single predicate
and the gate behavior end-to-end: an intraday frame outside session hours
produces no decisions while a daily frame still decides.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pandas as pd
import pytest

from quant.core import Delivered
from quant.data import Datatype, Subscription
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.strategies.base import Strategy
from quant.utils.strategy_config import BaseStrategyConfig
from quant.utils.time import DAILY_CADENCES, is_daily_cadence

_SPY = EquityInstrument(symbol="SPY", venue="backtest")

# The eight cadences the health scan flagged, split by expected classification.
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


# ── run-level gate (intraday vs daily outside session hours) ────────────────


class _DecideStrategy(Strategy):
    """Always returns one BUY order; the frame cadence comes from the fetch."""

    name = "cadence_gate_strategy"
    venue = "backtest"

    def __init__(self, cadence: str, frames: list[tuple[pd.Timestamp, str]]) -> None:
        super().__init__(_gate_config(cadence))
        self._frames = frames

    async def fetch(self, venue, *, stop=None, run_start=None):
        """Yield one hand-built frame per (instant, cadence) the test drives."""
        for now, cadence in self._frames:
            yield Delivered(pd.DataFrame(), now, cadence)

    def decide(self, data: object, portfolio: object) -> list[Any]:
        return [make_order(_SPY, "BUY", 1, strategy=self.name)]


def _gate_config(cadence: str) -> BaseStrategyConfig:
    """A valid framework config declaring one *cadence* subscription."""
    sub = Subscription(instrument=_SPY, datatype=Datatype.BARS, cadence=cadence)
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
        subscriptions=[sub],
        venue="backtest",
    )


def _gated_venue(is_open: bool) -> tuple[Any, list[Any]]:
    """A venue whose ``is_open_at`` answers the injected boolean.

    The spy execution client records every order the strategy submits; ``id``
    is a plain string (the run never resolves the venue by id on the decision
    path).
    """
    submitted: list[Any] = []

    class _SpyClient:
        def submit(self, order, **kwargs):
            submitted.append(order)
            return None

    class _Venue:
        id = "fake"
        _open = is_open

        def __init__(self) -> None:
            self.execution_client = _SpyClient()

        def is_open_at(self, now) -> bool:
            return self._open

    return _Venue(), submitted


@pytest.mark.parametrize("cadence", _INTRADAY_CADENCES)
def test_intraday_frame_outside_session_hours_produces_no_decisions(
    cadence: str,
) -> None:
    """A minute cadence frame at a closed venue is gated: no decide, no record."""
    strategy = _DecideStrategy(cadence, [(_OUTSIDE_SESSION, cadence)])
    venue, submitted = _gated_venue(is_open=False)

    records = asyncio.run(strategy.run(venue))

    assert submitted == []
    assert records == []


@pytest.mark.parametrize("cadence", _DAILY_CADENCES)
def test_daily_frame_outside_session_hours_still_decides(cadence: str) -> None:
    """A daily-or-longer cadence frame ignores the intraday session gate."""
    strategy = _DecideStrategy(cadence, [(_OUTSIDE_SESSION, cadence)])
    venue, submitted = _gated_venue(is_open=False)

    records = asyncio.run(strategy.run(venue))

    assert len(submitted) == 1
    assert len(records) == 1


def test_intraday_frame_inside_session_hours_decides() -> None:
    """Control: the gate must not starve a minute cadence during session."""
    strategy = _DecideStrategy("1m", [(_INSIDE_SESSION, "1m")])
    venue, submitted = _gated_venue(is_open=True)

    records = asyncio.run(strategy.run(venue))

    assert len(submitted) == 1
    assert len(records) == 1


def test_mixed_cadence_closed_venue_still_decides_daily_frame() -> None:
    """A closed venue gates only the intraday frame, not the daily one.

    One strategy yields an intraday frame then a daily frame for the same
    instant while the venue is closed: the intraday frame is dropped and the
    daily frame still decides — the venue-session gate is per-frame, so one
    gated frame never starves a daily decision.
    """
    at = pd.Timestamp("2024-01-02 13:00")
    strategy = _DecideStrategy("1h", [(at, "1h"), (at, "1d")])
    venue, submitted = _gated_venue(is_open=False)

    records = asyncio.run(strategy.run(venue))

    assert len(submitted) == 1
    assert len(records) == 1
