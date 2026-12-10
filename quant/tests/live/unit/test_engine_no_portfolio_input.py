"""The engine takes no portfolio input; it derives account/data from the venue.

Covers the ``decision-engine`` spec's venue-sourced requirement: no ``portfolio``
parameter/attribute on ``TradingEngine``, the author body's account comes from
the venue's account access (reconstruct_portfolio / venue.portfolio), and data
is served from the venue's data source (falling back when absent).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd
import pytest

from quant.core.engine import TradingEngine
from quant.data import Datatype, Subscription
from quant.instruments import EquityInstrument
from quant.portfolio import Portfolio
from quant.strategies.base import Strategy
from quant.utils.strategy_config import BaseStrategyConfig

_SPY = EquityInstrument(symbol="SPY", venue="alpaca")


@dataclass
class _Cfg(BaseStrategyConfig):
    PRE_LOAD_DAYS: int = 1
    INITIAL_CAPITAL: float = 100_000.0
    MAX_CONCURRENT_POSITIONS: int = 5
    STOP_LOSS_PERCENT: float = 0.30
    TAKE_PROFIT_PERCENT: float = 2.0
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 480
    MIN_SIGNAL_CONFIDENCE: float = 0.5
    BASE_SLIPPAGE_FACTOR: float = 0.001

    instruments: list = field(default_factory=lambda: [_SPY])
    subscriptions: list = field(
        default_factory=lambda: [
            Subscription(instrument=_SPY, datatype=Datatype.BARS, cadence="1m")
        ]
    )


class _Strat(Strategy):
    def __init__(self) -> None:
        self.name = "spy_paper"
        self.config = _Cfg()
        self.instruments = list(self.config.instruments)
        self.subscriptions = list(self.config.subscriptions)
        self.saw = None
        super().__init__()

    def decide(self, events, portfolio) -> list:
        self.saw = portfolio
        return []


class _AccVenue:
    """A live-venue double for the engine seam: open session, venue-owned
    account access + data source."""

    id = "alpaca"

    def __init__(self, portfolio: Portfolio | None = None) -> None:
        self.portfolio = portfolio
        self.reconstruct_calls = 0
        self.data_source = _BarsSource()

    def session_for(self, now):
        return None

    def is_open_at(self, now) -> bool:
        return True

    def allows_entry_at(self, now) -> bool:
        return True

    def reconstruct_portfolio(self, now=None):
        self.reconstruct_calls += 1
        return self.portfolio


class _BarsSource:
    def get_data(self, subscription, start, end, **kw):
        idx = pd.date_range(end=pd.Timestamp(end), periods=5, freq="1min")
        return pd.DataFrame(
            {
                "Open": [1] * 5,
                "High": [2] * 5,
                "Low": [1] * 5,
                "Close": [1.0] * 5,
                "Volume": [100] * 5,
            },
            index=idx,
        )


_NOW = pd.Timestamp("2024-06-03 15:00")


def test_engine_has_no_portfolio_parameter_or_attribute() -> None:
    with pytest.raises(TypeError):
        TradingEngine(_Strat(), portfolio=object())  # type: ignore[call-arg]
    eng = TradingEngine(_Strat())
    assert not hasattr(eng, "portfolio")


def test_engine_sources_account_from_venue_on_tick() -> None:
    eng = TradingEngine(_Strat())
    venue = _AccVenue(portfolio=Portfolio(starting_equity=100_000.0))
    eng.process_strategy(_Strat(), _NOW, venue)
    assert venue.reconstruct_calls == 1


def test_author_body_reads_venue_derived_portfolio() -> None:
    strat = _Strat()
    eng = TradingEngine(strat)
    venue = _AccVenue(portfolio=Portfolio(starting_equity=100_000.0))
    eng.process_strategy(strat, _NOW, venue)
    assert strat.saw is not None
    assert strat.saw.starting_equity == pytest.approx(100_000.0)


def test_engine_falls_back_to_venue_portfolio_without_reconstruct() -> None:
    strat = _Strat()
    eng = TradingEngine(strat)
    venue = _AccVenue(portfolio=Portfolio(starting_equity=42_000.0))
    venue.reconstruct_portfolio = None  # a venue with only a portfolio, no accessor
    eng.process_strategy(strat, _NOW, venue)
    assert strat.saw is not None
    assert strat.saw.starting_equity == pytest.approx(42_000.0)
