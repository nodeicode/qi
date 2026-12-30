"""A strategy owns the data handlers it reads; the host composes them.

The venue serves no market data, ``StrategyBase`` carries no data slot, and
there is no data protocol and no locator: a strategy that reads market data
takes its handlers through its own constructor and keeps them on attributes it
declares. These tests pin that contract — one handler, several handlers from
several sources, a loud failure when none was given, and the backtest
composition root: ``Backtester`` builds the run's replay handler and constructs
the strategy with it through ``strategy_build``. A live host does the same by
hand, passing the handlers it built to the strategy's constructor.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pandas as pd
import pytest

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.backtest.backtester import BacktestEnv, Backtester
from quant.core import Delivered, StrategyBase
from quant.instruments import EquityInstrument
from quant.strategies.example_equity.config import ExampleEquityConfig
from quant.strategies.example_equity.strategy import ExampleEquityStrategy
from quant.utils.time import closed_bar_asof
from tests._configs import FakeStrategyConfig


class _RecordedSource:
    """Serves one fixed frame for one kind and records every read it fulfils."""

    def __init__(self, frame: pd.DataFrame, kind: str = "bars") -> None:
        self._frame = frame
        self.kinds: tuple[str, ...] = (kind,)
        self.reads: list[tuple[str, str, pd.Timestamp, pd.Timestamp]] = []

    def get_data(
        self, instrument, kind, cadence, start, end, *, use_cache: bool = True
    ) -> pd.DataFrame:
        del use_cache
        assert kind in self.kinds, f"serves {self.kinds}, got {kind!r}"
        self.reads.append((kind, cadence, pd.Timestamp(start), pd.Timestamp(end)))
        return self._frame


def _bars() -> pd.DataFrame:
    """A short 1h bar series (enough rows for the strategy's MA lookback)."""
    idx = pd.date_range("2024-01-02 14:00", periods=12, freq="1h")
    close = 100.0 + pd.RangeIndex(len(idx))
    return pd.DataFrame(
        {
            "Open": close - 0.5,
            "High": close + 1.0,
            "Low": close - 1.0,
            "Close": close,
            "Volume": [1_000] * len(idx),
        },
        index=idx,
    )


def _quotes() -> pd.DataFrame:
    """A short 1h quote series: one mid per bar-open stamp."""
    idx = pd.date_range("2024-01-02 14:00", periods=4, freq="1h")
    return pd.DataFrame({"mid": 100.0 + pd.RangeIndex(len(idx))}, index=idx)


def _config(venue: str = "backtest") -> FakeStrategyConfig:
    """A probe config: one instrument and the venue its orders route to."""
    return FakeStrategyConfig(
        instruments=[EquityInstrument(symbol="SPY", venue=venue)],
        venue=venue,
    )


class _TwoSeriesStrategy(StrategyBase):
    """Holds two handlers — bars and quotes — injected through its constructor.

    The two sources share no interface beyond ``get_data``: each is read for
    the series it serves. Nothing on ``StrategyBase`` could hold both.
    """

    name = "two_series"
    venue = "backtest"

    def __init__(self, bars: Any = None, quotes: Any = None) -> None:
        self.bars = bars
        self.quotes = quotes
        self.config = _config()
        super().__init__(venue=self.config.venue)

    async def fetch(self, venue, *, stop=None, run_start=None):
        """Read one window from each injected handler and yield one frame."""
        instrument = self.config.instruments[0]
        bars = self.bars.get_data(instrument, "bars", "1h", "2024-01-01", "2024-02-01")
        quotes = self.quotes.get_data(
            instrument, "quotes", "1h", "2024-01-01", "2024-02-01"
        )
        yield Delivered({"bars": bars, "quotes": quotes}, bars.index[0])

    def decide(self, data, portfolio) -> list:
        return []


class _ComposedProbe(StrategyBase):
    """Records the handler it was constructed with; yields no frames."""

    name = "composed_probe"
    venue = "backtest"

    def __init__(self, *, bars: Any = None, venue: str = "backtest") -> None:
        self.bars = bars
        # What the host had injected by the time the run started.
        self.handler_at_run: Any = None
        self.config = _config(venue=venue)
        super().__init__(venue=self.config.venue)

    async def fetch(self, venue, *, stop=None, run_start=None):
        self.handler_at_run = self.bars
        for _ in ():
            yield  # pragma: no cover - marks the body as an async generator

    def decide(self, data, portfolio) -> list:
        return []


class _NoDataSourceProbe(StrategyBase):
    """Reads nothing: nothing is injected and the host must not need to."""

    name = "no_data_source_probe"

    def __init__(self) -> None:
        self.bars: Any = None
        self.config = _config(venue="alpaca")
        super().__init__(venue=self.config.venue)

    async def fetch(self, venue, *, stop=None, run_start=None):
        for _ in ():
            yield  # pragma: no cover - marks the body as an async generator

    def decide(self, data, portfolio) -> list:
        return []


# ── one handler, injected at construction ───────────────────────────────────
def test_constructor_injection_is_what_fetch_reads() -> None:
    frame = _bars()
    source = _RecordedSource(frame)
    strategy = ExampleEquityStrategy(ExampleEquityConfig(), bars=source)

    assert strategy.bars is source
    delivered = asyncio.run(_gather(strategy, run_start=frame.index[0]))

    assert delivered, "fetch must yield a frame per closed bar it serves"
    assert source.reads, "fetch must read through the injected handler"
    for kind, cadence, _, _ in source.reads:
        assert kind == "bars"
        assert cadence == "1h"
    # A bounded run walks every served bar in order, stamping each frame with
    # its own bar-open instant and cadence.
    assert [d.now for d in delivered] == list(frame.index)
    assert all(d.cadence == "1h" for d in delivered)
    assert all(d.data is frame for d in delivered)
    # One probe read finds the grid, then one lookback read per delivered frame
    # — each window ending at the last fully closed bar as of that frame's stamp.
    assert len(source.reads) == len(delivered) + 1
    assert [read[3] for read in source.reads[1:]] == [
        closed_bar_asof(ts, "1h") for ts in frame.index
    ]


# ── several handlers, which no single base slot could express ───────────────
def test_a_strategy_reads_two_handlers_from_two_sources() -> None:
    bars_source = _RecordedSource(_bars(), kind="bars")
    quotes_source = _RecordedSource(_quotes(), kind="quotes")
    strategy = _TwoSeriesStrategy(bars=bars_source, quotes=quotes_source)

    delivered = asyncio.run(_gather(strategy))

    assert len(delivered) == 1
    frame = delivered[0].data
    assert frame["bars"] is bars_source._frame
    assert frame["quotes"] is quotes_source._frame
    assert [kind for kind, *_ in bars_source.reads] == ["bars"]
    assert [kind for kind, *_ in quotes_source.reads] == ["quotes"]


# ── a strategy that reads must fail loudly on its own ───────────────────────
def test_fetch_without_a_handler_fails_loudly() -> None:
    """Nothing injected is the strategy's own problem to report."""
    strategy = ExampleEquityStrategy()

    assert strategy.bars is None  # nothing injected, and the base holds no slot
    with pytest.raises(RuntimeError, match="no bar handler was injected"):
        asyncio.run(_gather(strategy, run_start=_bars().index[0]))


# ── the backtester is a composition root ────────────────────────────────────
def test_backtester_composes_the_strategy_with_its_replay_handler() -> None:
    """``strategy_build`` receives the run's handler and builds the strategy."""
    captured: list[BacktestEnv] = []

    def build(env: BacktestEnv) -> _ComposedProbe:
        strategy = _ComposedProbe(bars=env.handlers["bars"])
        captured.append(env)
        return strategy

    backtester = Backtester(
        None,
        "2024-01-02",
        "2024-01-31",
        "SPY",
        data_handler=_RecordedSource(_bars()),
        strategy_build=build,
    )

    backtester.run_backtest()

    # The host hands over the per-run replay handler it built, already injected
    # by the time the strategy's own run starts.
    (env,) = captured
    assert isinstance(env.handlers["bars"], BacktestDataHandler)
    assert env.handlers["bars"] is backtester.strategy.bars
    assert backtester.strategy.handler_at_run is env.handlers["bars"]
    assert env.window == (backtester.preload_start, backtester.end_date)
    assert (env.start, env.end) == (backtester.start_date, backtester.end_date)


def test_backtester_keeps_a_strategy_it_was_handed() -> None:
    """A strategy passed ready-made runs as-is; nothing is attached to it."""
    strategy = _NoDataSourceProbe()
    backtester = Backtester(
        strategy,
        "2024-01-02",
        "2024-01-31",
        "SPY",
        data_handler=_RecordedSource(_bars()),
    )

    backtester.run_backtest()

    assert backtester.strategy is strategy
    assert strategy.bars is None
    assert backtester.records == []


def test_backtester_requires_a_strategy_or_a_builder() -> None:
    with pytest.raises(ValueError, match="strategy_build"):
        Backtester(
            None,
            "2024-01-02",
            "2024-01-31",
            "SPY",
            data_handler=_RecordedSource(_bars()),
        )


async def _gather(strategy: StrategyBase, *, run_start: pd.Timestamp | None = None):
    """Materialise one fetch stream into a list of delivered frames."""
    return [frame async for frame in strategy.fetch(object(), run_start=run_start)]
