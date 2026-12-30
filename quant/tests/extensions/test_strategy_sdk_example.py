"""Guards the add-a-strategy example in ``agents/strategy-sdk.md``.

The exact strategy / config / registry / run / backtest steps documented in
that agent doc are reproduced here so the doc's example is backed by a real
green test, and the strategy-contract scenarios (missing method rejected,
wrong config-type rejected, valid strategy accepted) hold for it. The example
strategy is written against the strategy-driven surface: typed instrument +
a venue, an async ``fetch`` reading windows from the bar handler the strategy
holds (``self.bars``, injected through its own constructor), and a single
author body ``decide``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar, cast

import numpy as np
import pandas as pd
import pytest

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.portfolio import Portfolio, Side
from quant.strategies import STRATEGY_REGISTRY, get_strategy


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
class DemoMAConfig:
    """A moving-average strategy's own config: its knobs, declarations, windows."""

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
    _unused_declarations: list = field(
        default_factory=lambda: [(_demo_instrument(), "bars", "1d")]
    )
    venue: str = "backtest"

    # strategy-specific params
    FAST_WINDOW: int = 5
    SLOW_WINDOW: int = 20


class DemoMAStrategy(StrategyBase):
    """Fast>slow → BUY, fast<slow → exit. One registry line; runs identically
    in backtest and live (fetch + venue are the only seams; the bar handler is
    injected into ``self.bars`` by the constructor)."""

    name: ClassVar[str] = "demo_ma"

    def __init__(self, config: DemoMAConfig | None = None, *, bars: Any = None) -> None:
        self.bars: Any = bars
        self.config = config or DemoMAConfig()
        super().__init__(venue=self.config.venue)

    async def fetch(self, venue, *, stop=None, run_start=None):
        """Read the daily window from the injected handler and yield one frame
        per bar: the lookback window ending at that bar's close."""
        if self.bars is None:
            raise RuntimeError(
                f"strategy {self.name!r} reads daily bars but was constructed "
                "without a bar handler; build it with bars=<handler>"
            )
        start = pd.Timestamp("2024-01-02") - pd.Timedelta(
            days=self.config.PRE_LOAD_DAYS
        )
        window = self.bars.get_data(
            self.config.instruments[0], "bars", "1d", start, pd.Timestamp("2024-06-28")
        )
        if window is None or window.empty:
            return
        window = window.sort_index()
        for closed in window.index:
            yield Delivered(window.loc[:closed], closed, "1d")

    def decide(self, data: object, portfolio: object) -> list:
        """Author body: exit on fast<slow, enter on fast>slow (no position)."""
        bars = cast("pd.DataFrame", data)
        if bars is None or bars.empty:
            return []
        close = bars["Close"]
        fast = close.rolling(self.config.FAST_WINDOW).mean()
        slow = close.rolling(self.config.SLOW_WINDOW).mean()
        if len(fast) < 2 or pd.isna(fast.iloc[-1]) or pd.isna(slow.iloc[-1]):
            return []
        out: list = []
        account = cast("Portfolio", portfolio)
        for pos in account.open_positions(self.name):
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
        if fast.iloc[-1] > slow.iloc[-1] and not account.open_positions(self.name):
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

    def get_data(self, instrument, kind, cadence, start, end, use_cache=True):
        del instrument, kind, cadence, use_cache
        s = pd.Timestamp(start)
        e = pd.Timestamp(end)
        return self._df.loc[(self._df.index >= s) & (self._df.index <= e)].copy()


# ── strategy-contract scenarios ─────────────────────────────────────────────
def test_valid_strategy_accepted() -> None:
    strategy = DemoMAStrategy()
    assert strategy.name == "demo_ma"
    assert strategy.venue == "backtest"
    assert callable(strategy.fetch)
    assert callable(strategy.decide)


def test_run_drives_decide_and_buys() -> None:
    """The run serves windows to ``decide`` and submits the BUY order.

    Runs the offline backtest and asserts the decision records contain a
    typed BUY order (the declarative replacement for the legacy
    indicator-injection ``run_signals`` behavior).
    """
    cfg = DemoMAConfig()
    bt = Backtester(
        None,
        "2024-01-02",
        "2024-06-28",
        "SPY",
        initial_capital=cfg.INITIAL_CAPITAL,
        preload_days=cfg.PRE_LOAD_DAYS,
        slippage=cfg.BASE_SLIPPAGE_FACTOR,
        data_handler=SynthDataHandler(),
        strategy_build=lambda env: DemoMAStrategy(cfg, bars=env.handlers["bars"]),
    )
    trades = bt.run_backtest()
    assert len(trades) >= 1
    order_sides = [
        item["side"]
        for entry in bt.records
        for item in entry.get("decisions", [])
        if item.get("kind") == "order"
    ]
    assert any(side.lower() == "buy" for side in order_sides)


def test_missing_fetch_rejected_at_construction() -> None:
    """A strategy carrying only a config + decide is rejected, naming ``fetch``."""

    class MissingFetch(StrategyBase):
        name = "missing_fetch"

        def __init__(self) -> None:
            self.config = DemoMAConfig()
            super().__init__(venue=self.config.venue)

        def decide(self, data: object, portfolio: object) -> list:
            return []

    with pytest.raises(TypeError) as exc:
        MissingFetch()
    assert "fetch" in str(exc.value)


def test_own_config_accepted_at_construction() -> None:
    """The base stores the strategy's config object and never type-checks it."""

    class OwnConfig(StrategyBase):
        name = "own_config"

        def __init__(self) -> None:
            self.config = "not-a-config"
            super().__init__()

        async def fetch(self, venue, *, stop=None, run_start=None):
            yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 15:00"), "1d")

        def decide(self, data: object, portfolio: object) -> list:
            return []

    assert OwnConfig().config == "not-a-config"


# ── end-to-end: one registry line → offline backtest ───────────────────────
def test_registry_resolves_demo_strategy() -> None:
    STRATEGY_REGISTRY["demo_ma"] = DemoMAStrategy
    assert get_strategy("demo_ma") is DemoMAStrategy


def test_offline_backtest_round_trip() -> None:
    cfg = DemoMAConfig()
    bt = Backtester(
        None,
        "2024-01-02",
        "2024-06-28",
        "SPY",
        initial_capital=cfg.INITIAL_CAPITAL,
        preload_days=cfg.PRE_LOAD_DAYS,
        slippage=cfg.BASE_SLIPPAGE_FACTOR,
        data_handler=SynthDataHandler(),
        strategy_build=lambda env: DemoMAStrategy(cfg, bars=env.handlers["bars"]),
    )
    trades = bt.run_backtest()
    bt.compute_equity_curve()
    assert len(trades) >= 1
    assert not bt.equity_curve.empty
