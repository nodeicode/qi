"""Golden decision sequence for example_equity's feed-driven fetch.

Rebuilds the offline backtest path directly over the stable synthetic 1h bars:
the strategy holds the seeded replay handler as its injected data source and
its execution client simulates fills in tradable space, exactly the seams a
restart of the strategy drives. The strategy's own ``fetch`` awaits the
handler's decision feed — one ``Delivered`` per ``(frame, stamp)`` item it
yields — and the unchanged author body decides; the frozen golden trade log
(entry/exit timestamps, quantities, prices, reasons) must come out
byte-identical — no engine, no per-bar host loop, no shared schedule.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator

import pandas as pd

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.portfolio import Portfolio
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


class _RecordedFeedHandler(BacktestDataHandler):
    """A replay handler that records every feed call a strategy makes."""

    def __init__(self, instrument, frame: pd.DataFrame) -> None:
        super().__init__()
        self.seed(instrument, "bars", "1h", frame)
        self.feeds: list[dict] = []

    async def feed(
        self,
        instrument,
        kind: str,
        cadence: str,
        *,
        lookback: pd.Timedelta | None = None,
        since: pd.Timestamp | str | None = None,
    ) -> AsyncIterator[tuple[pd.DataFrame, pd.Timestamp]]:
        self.feeds.append(
            {
                "instrument": instrument,
                "kind": kind,
                "cadence": cadence,
                "lookback": lookback,
                "since": since,
            }
        )
        async for item in super().feed(
            instrument, kind, cadence, lookback=lookback, since=since
        ):
            yield item


def _fixture_frame(cfg) -> pd.DataFrame:
    """The seeded 1h replay frame the wiring below hands the strategy."""
    start = pd.Timestamp(START_DATE)
    preload_start = (start - pd.Timedelta(days=cfg.PRE_LOAD_DAYS)).isoformat()
    return ExampleEquityDataHandler().get_data(
        cfg.instruments[0], "bars", "1h", preload_start, END_DATE
    )


def _run_backtest_once() -> list[dict]:
    """One offline run over the stable fixture, mirrored from the shipped
    backtester's wiring (prefetch → seed replay buffer → venue run)."""
    cfg = make_example_config()

    frame = _fixture_frame(cfg)
    handler = BacktestDataHandler()
    handler.seed(cfg.instruments[0], "bars", "1h", frame)

    # The strategy owns its data source (the host injects it); the venue owns
    # only session + execution.
    strategy = ExampleEquityStrategy(cfg, data=handler)
    venue = BacktestVenue()
    client = BacktestExecutionClient(
        config=cfg,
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
    """The feed-driven fetch + unchanged decide reproduce every frozen trade."""
    produced = _run_backtest_once()
    golden = json.loads(GOLDEN_JSON.read_text())["trades"]
    assert produced == golden


def test_fetch_makes_one_bounded_feed_call_over_the_fixture() -> None:
    """Fetch is one ``feed`` call: the handler owns cadence, lookback and window.

    ``run_start`` reaches the feed as ``since`` and the config's
    ``BARS_LOOKBACK_DAYS`` reaches it as ``lookback``; the strategy itself
    walks no grid and pulls no warmup read.
    """
    cfg = make_example_config()
    frame = _fixture_frame(cfg)
    handler = _RecordedFeedHandler(cfg.instruments[0], frame)
    strategy = ExampleEquityStrategy(cfg, data=handler)

    delivered = asyncio.run(
        _gather(strategy.fetch(BacktestVenue(), run_start=pd.Timestamp(START_DATE)))
    )

    assert len(handler.feeds) == 1, "fetch must make exactly one feed call"
    call = handler.feeds[0]
    assert call["instrument"] is cfg.instruments[0]
    assert call["kind"] == "bars"
    assert call["cadence"] == "1h"
    assert call["since"] == pd.Timestamp(START_DATE)
    assert call["lookback"] == pd.Timedelta(days=cfg.BARS_LOOKBACK_DAYS)

    # One ``Delivered`` per fed item, ascending, each stamped with the item's
    # event instant — the bar-open stamp the session gate and fill clock key on.
    served = frame.sort_index().index
    assert [d.now for d in delivered] == list(served)
    assert [d.now for d in delivered] == sorted(d.now for d in delivered)
    assert all(d.cadence == "1h" for d in delivered)


def test_live_fetch_starts_from_the_first_frame_the_source_yields() -> None:
    """A live pass passes no bound, so the feed's first item is the first frame."""
    cfg = make_example_config()
    frame = _fixture_frame(cfg)
    handler = _RecordedFeedHandler(cfg.instruments[0], frame)
    strategy = ExampleEquityStrategy(cfg, data=handler)

    delivered = asyncio.run(_gather(strategy.fetch(BacktestVenue())))

    assert handler.feeds[0]["since"] is None
    assert delivered[0].now == frame.index[0]
    assert [d.now for d in delivered] == list(frame.sort_index().index)


async def _gather(frames) -> list:
    """Materialise one async fetch stream into a list of delivered frames."""
    return [frame async for frame in frames]
