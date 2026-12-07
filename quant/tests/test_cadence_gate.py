"""Pinned cadence classification + the engine's session-hours gate.

The engine gates intraday decision ticks on the venue's session calendar and
never gates daily-or-longer ticks (a daily bar represents its whole trading
session). The classifier behind that gate is one canonical leaf predicate —
``quant.utils.time.is_daily_cadence`` — shared by the engine, the data-handler
timestamp boundary (``data/_times.to_naive_index`` / ``assert_canonical_index``)
and the daily entry/close clock math in ``utils.time``.

These tests pin every cadence's classification through that single predicate
and the gate behavior end-to-end: an intraday tick outside session hours
produces no decisions while a daily tick still decides.
"""

from __future__ import annotations

from typing import Any, ClassVar

import pandas as pd
import pytest

from quant.core.engine import TradingEngine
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


# ── engine-level gate (intraday vs daily outside session hours) ──────────────


class _DecideStrategy(Strategy):
    """Always returns one BUY order; the cadence comes from the injected config."""

    name = "cadence_gate_strategy"
    venue = "backtest"

    def decide(self, events, portfolio) -> list[Any]:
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


class _BarsHandler:
    """Serves one closed bar frame per subscription (never fetched empty)."""

    def get_data(self, sub, start, end):
        idx = pd.DatetimeIndex([pd.Timestamp(end).normalize()])
        return pd.DataFrame({"close": [100.0], "adjusted_close": [100.0]}, index=idx)


def _gated_venue(is_open: bool) -> tuple[Any, list[Any]]:
    """A venue whose ``is_open_at`` answers the injected boolean.

    The spy execution client records every order the engine submits; the bars
    handler is wired as the venue data source. ``id`` is a plain string (the
    engine never resolves the venue by id on the decision path).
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
            self.data_source = _BarsHandler()
            self.execution_client = _SpyClient()

        def is_open_at(self, now) -> bool:
            return self._open

    return _Venue(), submitted


def _engine(cadence: str) -> TradingEngine:
    strategy = _DecideStrategy()
    strategy.config = _gate_config(cadence)
    return TradingEngine(strategy, data_handler=_BarsHandler())


@pytest.mark.parametrize("cadence", _INTRADAY_CADENCES)
def test_intraday_tick_outside_session_hours_produces_no_decisions(
    cadence: str,
) -> None:
    """A minute cadence at a closed venue is gated: no decide, no transcript."""
    engine = _engine(cadence)
    venue, submitted = _gated_venue(is_open=False)

    engine.process_strategy(engine.strategy, _OUTSIDE_SESSION, venue)

    assert submitted == []
    assert engine.transcript == []


@pytest.mark.parametrize("cadence", _DAILY_CADENCES)
def test_daily_tick_outside_session_hours_still_decides(cadence: str) -> None:
    """A daily-or-longer cadence ignores the intraday session gate."""
    engine = _engine(cadence)
    venue, submitted = _gated_venue(is_open=False)

    engine.process_strategy(engine.strategy, _OUTSIDE_SESSION, venue)

    assert len(submitted) == 1
    assert len(engine.transcript) == 1


def test_intraday_tick_inside_session_hours_decides() -> None:
    """Control: the gate must not starve a minute cadence during session."""
    engine = _engine("1m")
    venue, submitted = _gated_venue(is_open=True)

    engine.process_strategy(engine.strategy, _INSIDE_SESSION, venue)

    assert len(submitted) == 1
    assert len(engine.transcript) == 1


def test_mixed_cadence_closed_venue_still_serves_daily_bar() -> None:
    """A closed venue gates only the intraday subscription, not the daily one.

    With a strategy subscribed to both ``1h`` and ``1d``, a tick where both
    are due and the venue is closed previously dropped the entire tick (the
    minute gate returned early, taking the due daily bar with it). The gate
    must filter out only the intraday subscription so the daily bar still
    decides.
    """
    aapl = EquityInstrument(symbol="AAPL", venue="backtest")
    subs = [
        Subscription(instrument=_SPY, datatype=Datatype.BARS, cadence="1h"),
        Subscription(instrument=aapl, datatype=Datatype.BARS, cadence="1d"),
    ]
    config = BaseStrategyConfig(
        PRE_LOAD_DAYS=5,
        INITIAL_CAPITAL=100_000.0,
        MAX_CONCURRENT_POSITIONS=1,
        STOP_LOSS_PERCENT=0.05,
        TAKE_PROFIT_PERCENT=-1.0,
        USE_TRAIL_LOSS=False,
        MAX_HOLDING_MINUTES=60 * 24 * 30,
        MIN_SIGNAL_CONFIDENCE=0.0,
        BASE_SLIPPAGE_FACTOR=0.0,
        instruments=[_SPY, aapl],
        subscriptions=subs,
        venue="backtest",
    )
    strategy = _DecideStrategy()
    strategy.config = config
    engine = TradingEngine(strategy, data_handler=_BarsHandler())
    venue, submitted = _gated_venue(is_open=False)

    # 13:00: both the 1h and the daily bar are due, venue is closed.
    engine.process_strategy(engine.strategy, pd.Timestamp("2024-01-02 13:00"), venue)

    # The intraday gate is applied to the 1h only; the daily bar still decides.
    assert len(submitted) == 1
    assert len(engine.transcript) == 1


# ===========================================================================
# Due-only events semantics (P0.9) — non-advanced subscriptions read None
# ===========================================================================


class _CaptureStrategy(Strategy):
    """Records every events object the engine hands over (due-only pin)."""

    name = "capture_multi"
    venue = "backtest"

    def __init__(self) -> None:
        self.seen: list[Any] = []
        super().__init__()

    def decide(self, events, portfolio) -> list[Any]:
        self.seen.append(events)
        return []


class TestEventsDueOnly:
    """A tick serves events for the advanced (due) subscriptions only.

    Two subscriptions (1h + 1d) share one tick timeline: at 13:00 both are
    due; at 14:00 only the 1h cadence has closed a new bar, so the daily
    subscription is absent from the events stream and reads ``None`` — the
    intended (documented) due-only semantics, not a per-symbol cache read.
    """

    def _duo_cadence_engine(self) -> TradingEngine:
        aapl = EquityInstrument(symbol="AAPL", venue="backtest")
        subs = [
            Subscription(instrument=_SPY, datatype=Datatype.BARS, cadence="1h"),
            Subscription(instrument=aapl, datatype=Datatype.BARS, cadence="1d"),
        ]
        config = BaseStrategyConfig(
            PRE_LOAD_DAYS=5,
            INITIAL_CAPITAL=100_000.0,
            MAX_CONCURRENT_POSITIONS=1,
            STOP_LOSS_PERCENT=0.05,
            TAKE_PROFIT_PERCENT=-1.0,
            USE_TRAIL_LOSS=False,
            MAX_HOLDING_MINUTES=60 * 24 * 30,
            MIN_SIGNAL_CONFIDENCE=0.0,
            BASE_SLIPPAGE_FACTOR=0.0,
            instruments=[_SPY, aapl],
            subscriptions=subs,
            venue="backtest",
        )
        strategy = _CaptureStrategy()
        strategy.config = config
        return TradingEngine(strategy, data_handler=_BarsHandler())

    def test_first_tick_carries_both_subscriptions(self) -> None:
        engine = self._duo_cadence_engine()
        venue, _ = _gated_venue(is_open=True)

        engine.process_strategy(
            engine.strategy, pd.Timestamp("2024-01-02 13:00"), venue
        )

        assert len(engine.strategy.seen) == 1
        events = engine.strategy.seen[0]
        both = events.bars()
        assert isinstance(both, dict) and set(both) == {"SPY", "AAPL"}
        assert not events.bars("SPY").empty and not events.bars("AAPL").empty

    def test_non_advanced_subscription_reads_none(self) -> None:
        engine = self._duo_cadence_engine()
        venue, _ = _gated_venue(is_open=True)

        engine.process_strategy(
            engine.strategy, pd.Timestamp("2024-01-02 13:00"), venue
        )
        # 14:00: the 1h bar closed at 13:00 (due); the daily session bar has
        # not advanced (still 2024-01-01) — due-only means only SPY is served.
        engine.process_strategy(
            engine.strategy, pd.Timestamp("2024-01-02 14:00"), venue
        )

        assert len(engine.strategy.seen) == 2
        events = engine.strategy.seen[1]
        # One due subscription -> a lone frame, not a symbol-keyed dict.
        lone = events.bars()
        assert isinstance(lone, pd.DataFrame)
        spy_frame = events.bars("SPY")
        assert isinstance(spy_frame, pd.DataFrame) and not spy_frame.empty
        # Typed decision seam (spec `decision-engine`): a non-advanced
        # subscription reads as an empty frame, never None.
        assert isinstance(events.bars("AAPL"), pd.DataFrame)
        assert events.bars("AAPL").empty
