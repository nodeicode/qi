"""A strategy owns the data handlers it reads; the base owns none.

The venue serves no market data and ``StrategyBase`` carries no data slot, so
every handler a strategy reads lives on an attribute the strategy itself
declares. These tests pin that ownership: the ``bind_data(source)`` convention
the hosts honour, a strategy reading several handlers at once, a loud failure
when nothing was bound, and the two hosts (the backtester and the trader) that
call ``bind_data`` when the strategy defines it.
"""

from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pandas as pd
import pytest

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.instruments import EquityInstrument
from quant.strategies.example_equity.strategy import (
    ExampleEquityConfig,
    ExampleEquityStrategy,
)
from quant.utils.strategy_config import BaseStrategyConfig
from quant.utils.time import closed_bar_asof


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


def _config(venue: str = "backtest") -> BaseStrategyConfig:
    """Minimal valid config declaring one instrument and a venue."""
    return BaseStrategyConfig(
        PRE_LOAD_DAYS=5,
        INITIAL_CAPITAL=10_000.0,
        MAX_CONCURRENT_POSITIONS=1,
        STOP_LOSS_PERCENT=0.30,
        TAKE_PROFIT_PERCENT=-1.0,
        USE_TRAIL_LOSS=False,
        MAX_HOLDING_MINUTES=43_200,
        MIN_SIGNAL_CONFIDENCE=0.0,
        BASE_SLIPPAGE_FACTOR=0.0,
        instruments=[EquityInstrument(symbol="SPY", venue=venue)],
        venue=venue,
    )


class _TwoSeriesStrategy(StrategyBase):
    """Holds two handlers — bars and quotes — and reads both in ``fetch``.

    The two sources share no interface beyond ``get_data``: each is read for
    the series it serves. Nothing on ``StrategyBase`` could hold both.
    """

    name = "two_series"
    venue = "backtest"

    def __init__(self, bars: Any = None, quotes: Any = None) -> None:
        self.bars = bars
        self.quotes = quotes
        super().__init__(_config())

    async def fetch(self, venue, *, stop=None, run_start=None):
        """Read one window from each bound handler and yield one frame."""
        instrument = self.config.instruments[0]
        bars = self.bars.get_data(instrument, "bars", "1h", "2024-01-01", "2024-02-01")
        quotes = self.quotes.get_data(
            instrument, "quotes", "1h", "2024-01-01", "2024-02-01"
        )
        yield Delivered({"bars": bars, "quotes": quotes}, bars.index[0])

    def decide(self, data, portfolio) -> list:
        return []


class _BinderProbe(StrategyBase):
    """Records the handler a host binds; yields no frames of its own."""

    name = "binder_probe"

    def __init__(self, venue: str = "backtest") -> None:
        self.bars: Any = None
        # What the host had bound by the time the run started.
        self.bound_at_run: Any = None
        super().__init__(_config(venue=venue))

    def bind_data(self, source: Any) -> None:
        self.bars = source

    async def fetch(self, venue, *, stop=None, run_start=None):
        self.bound_at_run = self.bars
        for _ in ():
            yield  # pragma: no cover - marks the body as an async generator

    def decide(self, data, portfolio) -> list:
        return []


class _NoBinderProbe(StrategyBase):
    """Reads nothing and defines no ``bind_data``: the host must leave it alone."""

    name = "no_binder_probe"

    def __init__(self) -> None:
        self.bars: Any = None
        super().__init__(_config(venue="alpaca"))

    async def fetch(self, venue, *, stop=None, run_start=None):
        for _ in ():
            yield  # pragma: no cover - marks the body as an async generator

    def decide(self, data, portfolio) -> list:
        return []


# ── one handler, bound through the strategy's own convention ────────────────
def test_bind_data_attaches_the_handler_fetch_reads() -> None:
    frame = _bars()
    source = _RecordedSource(frame)
    strategy = ExampleEquityStrategy(ExampleEquityConfig())
    strategy.bind_data(source)

    assert strategy.bars is source

    delivered = asyncio.run(_gather(strategy, run_start=frame.index[0]))

    assert delivered, "fetch must yield a frame per closed bar it serves"
    assert source.reads, "fetch must read through the bound handler"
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


def test_constructor_accepts_the_handler_directly() -> None:
    """A host that already has the handler passes it in — no second binding."""
    frame = _bars()
    source = _RecordedSource(frame)
    strategy = ExampleEquityStrategy(ExampleEquityConfig(), bars=source)

    assert strategy.bars is source
    delivered = asyncio.run(_gather(strategy, run_start=frame.index[0]))
    assert [d.now for d in delivered] == list(frame.index)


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
def test_fetch_without_a_bound_handler_fails_loudly() -> None:
    """No host binding is the strategy's own problem to report."""
    strategy = ExampleEquityStrategy()

    assert strategy.bars is None  # nothing bound, and the base holds no slot
    with pytest.raises(RuntimeError, match="no bar handler is bound"):
        asyncio.run(_gather(strategy, run_start=_bars().index[0]))


# ── the hosts call bind_data ────────────────────────────────────────────────
def test_backtester_binds_its_replay_handler_to_the_strategy() -> None:
    strategy = _BinderProbe()
    backtester = Backtester(
        strategy.config,
        strategy,
        "2024-01-02",
        "2024-01-31",
        "SPY",
        data_handler=_RecordedSource(_bars()),
    )

    backtester.run_backtest()

    # The host hands over the per-run replay handler it built, and it is
    # already in place by the time the strategy's own run starts.
    assert isinstance(strategy.bars, BacktestDataHandler)
    assert strategy.bound_at_run is strategy.bars


def test_backtester_leaves_a_strategy_without_a_binder_alone() -> None:
    """A strategy that reads nothing defines no binder and still runs."""
    strategy = _NoBinderProbe()
    backtester = Backtester(
        strategy.config,
        strategy,
        "2024-01-02",
        "2024-01-31",
        "SPY",
        data_handler=_RecordedSource(_bars()),
    )

    backtester.run_backtest()

    assert strategy.bars is None
    assert backtester.records == []


def test_trader_binds_its_per_venue_source_to_each_strategy() -> None:
    """The trader's venue wiring hands each strategy its venue's source."""
    bound = _BinderProbe(venue="alpaca")
    untouched = _NoBinderProbe()
    source = _RecordedSource(_bars())

    # The trader shell carries only what its venue wiring reads: this is the
    # binding step, not a trader boot (no credentials, no config backend).
    from quant.live.trader import UnifiedTrader

    trader = UnifiedTrader.__new__(UnifiedTrader)
    trader.logger = logging.getLogger("quant.tests.binder")
    trader.clients = {}
    trader.strategies = [bound, untouched]
    trader._data_sources = {}
    trader.venues = {}

    with (
        patch("quant.live.trader.AlpacaDataHandler", return_value=source),
        patch("quant.live.trader._build_one_venue", return_value=SimpleNamespace()),
    ):
        trader._build_venues()

    assert bound.bars is source
    assert untouched.bars is None
    assert trader._data_sources == {"alpaca": source}


async def _gather(strategy: StrategyBase, *, run_start: pd.Timestamp | None = None):
    """Materialise one fetch stream into a list of delivered frames."""
    return [frame async for frame in strategy.fetch(object(), run_start=run_start)]
