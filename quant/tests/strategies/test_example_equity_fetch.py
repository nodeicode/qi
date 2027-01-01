"""Golden decision sequence for example_equity's data-source-driven fetch.

Rebuilds the offline backtest path directly over the stable synthetic 1h bars:
the strategy holds the seeded replay buffer as its own bar handler and its
execution client simulates fills in tradable space, exactly the seams a restart
of the strategy drives. The strategy's own ``fetch`` iterates the served bar
index through ``self.bars.get_data`` (one ``Delivered`` per closed bar) and the
unchanged author body decides; the frozen golden trade log (entry/exit
timestamps, quantities, prices, reasons) must come out byte-identical — no
engine, no per-bar host loop, no shared schedule.
"""

from __future__ import annotations

import asyncio
import json

import pandas as pd

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.portfolio import Portfolio
from quant.strategies.example_equity.config import ExampleEquityConfig
from quant.strategies.example_equity.strategy import ExampleEquityStrategy
from quant.venue import BacktestExecutionClient, BacktestVenue

from ..backtest.example_equity_fixtures import (
    END_DATE,
    GOLDEN_JSON,
    START_DATE,
    TICKER,
    ExampleEquityDataHandler,
    make_example_config,
)


def _run_backtest_once() -> list[dict]:
    """One offline run over the stable fixture, mirrored from the shipped
    backtester's wiring (prefetch → seed replay buffer → venue run)."""
    cfg = make_example_config()

    start = pd.Timestamp(START_DATE)
    preload_start = (start - pd.Timedelta(days=cfg.PRE_LOAD_DAYS)).isoformat()
    frame = ExampleEquityDataHandler().get_data(
        cfg.instruments[0], "bars", "1h", preload_start, END_DATE
    )
    handler = BacktestDataHandler()
    handler.seed(cfg.instruments[0], "bars", "1h", frame)

    # The strategy owns its bar handler; the venue owns only session +
    # execution.
    strategy = ExampleEquityStrategy(cfg, bars=handler)
    venue = BacktestVenue()
    client = BacktestExecutionClient(
        data_delay=cfg.DATA_DELAY,
        slippage_factor=cfg.BASE_SLIPPAGE_FACTOR,
        ticker=TICKER,
        df_manage=frame.sort_index(),
        active_positions=[],
        trade_log=[],
        starting_equity=cfg.INITIAL_CAPITAL,
        running_equity=cfg.INITIAL_CAPITAL,
        portfolio=Portfolio(starting_equity=cfg.INITIAL_CAPITAL),
        venue="backtest",
    )
    venue.execution_client = client

    # run_start marks the backtest replay mode (live passes no bound).
    asyncio.run(strategy.run(venue, run_start=pd.Timestamp(START_DATE)))
    client.force_close_remaining()

    def _iso(value) -> str:
        return pd.Timestamp(value).isoformat()

    return [
        {k: _iso(v) if isinstance(v, pd.Timestamp) else v for k, v in row.items()}
        for row in client.trade_log
    ]


def test_fetch_reproduces_golden_decision_sequence() -> None:
    """The source-driven fetch + unchanged decide reproduce every frozen trade."""
    produced = _run_backtest_once()
    golden = json.loads(GOLDEN_JSON.read_text())["trades"]
    assert produced == golden


def test_fetch_dispatches_one_frame_per_closed_bar() -> None:
    """Fetch yields one Delivered per bar-open stamp the handler serves, in order.

    The grid is the bound handler's 1h index over the fixture — the same
    deterministic bar stamps the frozen run walks — and each frame's ``now`` is
    its bar-open instant (the tick the session gate and fill clock key on).
    """
    cfg = make_example_config()

    start = pd.Timestamp(START_DATE)
    preload_start = (start - pd.Timedelta(days=cfg.PRE_LOAD_DAYS)).isoformat()
    frame = ExampleEquityDataHandler().get_data(
        cfg.instruments[0], "bars", "1h", preload_start, END_DATE
    )
    handler = BacktestDataHandler()
    handler.seed(cfg.instruments[0], "bars", "1h", frame)
    strategy = ExampleEquityStrategy(cfg, bars=handler)
    venue = BacktestVenue()

    delivered = asyncio.run(
        _gather(strategy.fetch(venue, run_start=pd.Timestamp(START_DATE)))
    )
    served = frame.sort_index().index

    assert [d.now for d in delivered] == list(served)
    assert all(d.cadence == "1h" for d in delivered)


async def _gather(frames) -> list:
    """Materialise one async fetch stream into a list of delivered frames."""
    return [frame async for frame in frames]
