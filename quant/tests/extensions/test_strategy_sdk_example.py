"""Guards the add-a-strategy example in ``agents/strategy-sdk.md``.

The exact strategy / config / registry / backtest steps documented in that
agent doc are reproduced here so the doc's example is backed by a real green
test, and the spec `strategy-sdk` scenarios (missing method rejected, wrong
config-type rejected, valid strategy accepted) hold for it. The example
strategy is written against the strategy-owned surface: typed instrument +
``Feed`` declaration + a venue, with a data entry ``fetch(now, venue)`` and a
single author body ``decide(data, portfolio)`` inheriting ``StrategyBase.run``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

import numpy as np
import pandas as pd
import pytest

from quant.backtest.backtester import Backtester
from quant.data import Feed
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.portfolio import Side
from quant.strategies import STRATEGY_REGISTRY, get_strategy
from quant.strategies.base import Strategy
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue.base import Venue


# ── the doc's example strategy (mirrors agents/strategy-sdk.md) ──────────────
def _demo_instrument() -> EquityInstrument:
    """The traded equity instrument (venue ``backtest``, one-lot precision)."""
    return EquityInstrument(
        symbol="SPY",
        venue="backtest",
        price_precision=2,
        lot_size=1,
    )


@dataclass
class DemoMAConfig(BaseStrategyConfig):
    """A moving-average strategy's config: framework fields + MA windows."""

    PRE_LOAD_DAYS: int = 60
    INITIAL_CAPITAL: float = 100_000.0
    MAX_CONCURRENT_POSITIONS: int = 1
    STOP_LOSS_PERCENT: float = 0.05
    TAKE_PROFIT_PERCENT: float = -1.0  # disabled sentinel
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 60 * 24 * 30
    MIN_SIGNAL_CONFIDENCE: float = 0.0
    BASE_SLIPPAGE_FACTOR: float = 0.001

    # --- Declarative declarations ---
    instruments: list = field(default_factory=lambda: [_demo_instrument()])
    feeds: list = field(
        default_factory=lambda: [Feed(symbol="SPY", venue="backtest", cadence="1d")]
    )
    venue: str = "backtest"

    # strategy-specific params
    FAST_WINDOW: int = 5
    SLOW_WINDOW: int = 20


class DemoMAStrategy(Strategy):
    """Fast>slow → BUY, fast<slow → exit. One registry line; runs identically
    in backtest and live (the venue is the only seam)."""

    name: ClassVar[str] = "demo_ma"
    venue: ClassVar[str] = "backtest"

    def __init__(self, config: DemoMAConfig | None = None) -> None:
        self.config = config or DemoMAConfig()
        super().__init__()

    def fetch(self, now: object, venue: Venue) -> None:
        """Data entry: publish the just-closed daily window (cadence-advanced)."""
        data_source = getattr(venue, "data_source", None)
        for feed in self.feeds:
            boundary = self.next_closed(feed, now)
            if boundary is None:
                continue
            get_data = getattr(data_source, "get_data", None)
            if get_data is None:
                continue
            start = boundary - pd.Timedelta(days=int(self.config.BARS_LOOKBACK_DAYS))
            window = get_data(feed, start, boundary)
            self.publish(feed, window, now=now)
            self.advance_closed(feed, boundary)

    def decide(self, data: object, portfolio: object) -> list:
        """Author body: exit on fast<slow, enter on fast>slow (no position)."""
        bars = data if isinstance(data, pd.DataFrame) else pd.DataFrame()
        if bars.empty:
            return []
        close = bars["Close"]
        fast = close.rolling(self.config.FAST_WINDOW).mean()
        slow = close.rolling(self.config.SLOW_WINDOW).mean()
        if len(fast) < 2 or pd.isna(fast.iloc[-1]) or pd.isna(slow.iloc[-1]):
            return []
        out: list = []
        for pos in portfolio.open_positions(self.name):
            if fast.iloc[-1] < slow.iloc[-1]:
                # An exit is the opposite-side order at the open qty, reason
                # on ``tag`` — no separate exit-intent type.
                side = Side.SELL if pos.direction > 0 else Side.BUY
                out.append(
                    make_order(
                        self.config.instruments[0],
                        side,
                        pos.qty,
                        strategy=self.name,
                        tag="fast<slow",
                    )
                )
        if fast.iloc[-1] > slow.iloc[-1] and not portfolio.open_positions(self.name):
            instrument = self.config.instruments[0]
            out.append(make_order(instrument, Side.BUY, 100, strategy=self.name))
        return out


class SynthDataHandler:
    """Deterministic offline bars (mirrors agents/strategy-sdk.md / quickstart)."""

    def __init__(self, days: int = 300) -> None:
        idx = pd.date_range("2023-06-01", periods=days, freq="B")
        close = 100.0 + 25.0 * np.sin(np.arange(len(idx)) / 12.0)
        self._df = pd.DataFrame(
            {
                "Open": close - 0.5,
                "High": close + 1.0,
                "Low": close - 1.0,
                "Close": close,
                "Volume": [1_000_000] * len(idx),
            },
            index=idx,
        )

    def get_data(self, feed, start, end, use_cache=True, adjustment=None):
        del feed, use_cache, adjustment
        s = pd.Timestamp(start)
        e = pd.Timestamp(end)
        return self._df.loc[(self._df.index >= s) & (self._df.index <= e)].copy()


# ── spec scenarios ──────────────────────────────────────────────────────────
def test_valid_strategy_accepted() -> None:
    strategy = DemoMAStrategy()
    assert isinstance(strategy, Strategy)
    assert isinstance(strategy.config, BaseStrategyConfig)
    assert strategy.feeds[0].cadence == "1d"


def test_run_drives_decide_and_buys() -> None:
    """The strategy-owned run serves closed bars to ``decide`` and submits.

    Runs the offline backtest and asserts the decision record contains a typed
    BUY order (the declarative replacement for the legacy indicator-injection
    behavior).
    """
    cfg = DemoMAConfig()
    bt = Backtester(
        cfg,
        DemoMAStrategy(cfg),
        "2024-01-02",
        "2024-06-28",
        "SPY",
        data_handler=SynthDataHandler(),
    )
    trades = bt.run_backtest()
    assert len(trades) >= 1
    order_sides = [
        item["side"]
        for record in bt.strategy.records
        for item in record.get("decisions", [])
        if item.get("kind") == "order"
    ]
    assert any(side.lower() == "buy" for side in order_sides)


def test_missing_decide_rejected_at_construction() -> None:
    """A strategy that provides only ``fetch`` is rejected, naming ``decide``."""

    class NoDecide(Strategy):
        name = "no_decide"

        def fetch(self, now, venue) -> None:
            del now, venue

    with pytest.raises(TypeError) as exc:
        NoDecide(DemoMAConfig())
    assert "decide" in str(exc.value)


def test_missing_fetch_rejected_at_construction() -> None:
    """A strategy that provides only ``decide`` is rejected, naming ``fetch``."""

    class NoFetch(Strategy):
        name = "no_fetch"

        def decide(self, data, portfolio) -> list:
            del data, portfolio
            return []

    with pytest.raises(TypeError) as exc:
        NoFetch(DemoMAConfig())
    assert "fetch" in str(exc.value)


def test_legacy_three_method_strategy_rejected() -> None:
    """The 3-method contract (no fetch/decide surface) is rejected, not run."""

    class Legacy(Strategy):
        name = "legacy"

        def calculate_indicators(self, df, **kw):
            return df

        def generate_signals(self, df):
            return df

        def manage_trade(self, position, df):
            return -1

    with pytest.raises(TypeError) as exc:
        Legacy(DemoMAConfig())
    assert "fetch" in str(exc.value)
    assert "decide" in str(exc.value)


def test_wrong_config_type_rejected_at_construction() -> None:
    class BadConfig(DemoMAStrategy):
        def __init__(self) -> None:
            super().__init__(config="not-a-config")  # type: ignore[arg-type]

    with pytest.raises(TypeError) as exc:
        BadConfig()
    assert "BaseStrategyConfig" in str(exc.value)


# ── end-to-end: one registry line → offline backtest ───────────────────────
def test_registry_resolves_demo_strategy() -> None:
    STRATEGY_REGISTRY["demo_ma"] = DemoMAStrategy
    assert get_strategy("demo_ma") is DemoMAStrategy


def test_offline_backtest_round_trip() -> None:
    cfg = DemoMAConfig()
    bt = Backtester(
        cfg,
        DemoMAStrategy(cfg),
        "2024-01-02",
        "2024-06-28",
        "SPY",
        data_handler=SynthDataHandler(),
    )
    trades = bt.run_backtest()
    bt.compute_equity_curve()
    assert len(trades) >= 1
    assert not bt.equity_curve.empty
