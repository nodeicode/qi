"""A strategy owns the data source its host injects.

The venue serves no market data, so every read a strategy makes goes through
``self.data`` — the port from ``quant.data.DataSourceProtocol``. These tests
pin the two halves of that contract: the constructor accepts a source and
``fetch`` reads it, and a strategy that reads without one fails loudly instead
of silently deciding on nothing.
"""

from __future__ import annotations

import asyncio

import pandas as pd
import pytest

from quant.strategies.example_equity.strategy import (
    ExampleEquityConfig,
    ExampleEquityStrategy,
)
from quant.utils.time import closed_bar_asof


class _RecordedSource:
    """Serves a fixed 1h bar frame and records every read it fulfils."""

    kinds: tuple[str, ...] = ("bars",)

    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame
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


def test_strategy_receives_its_source_and_fetch_reads_it() -> None:
    """The injected source is stored on the strategy and ``fetch`` reads it."""
    frame = _bars()
    source = _RecordedSource(frame)
    strategy = ExampleEquityStrategy(ExampleEquityConfig(), data=source)

    assert strategy.data is source

    delivered = asyncio.run(_gather(strategy, run_start=frame.index[0]))

    assert delivered, "fetch must yield a frame per closed bar it serves"
    assert source.reads, "fetch must read through the injected source"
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


def test_fetch_without_a_source_fails_loudly() -> None:
    """A strategy that reads must raise a clear error, never decide on nothing."""
    strategy = ExampleEquityStrategy()

    assert strategy.data is None  # a data source is optional at construction
    with pytest.raises(RuntimeError, match="no data source"):
        asyncio.run(_gather(strategy, run_start=_bars().index[0]))


async def _gather(
    strategy: ExampleEquityStrategy, *, run_start: pd.Timestamp | None = None
) -> list:
    """Materialise one fetch stream into a list of delivered frames."""
    return [frame async for frame in strategy.fetch(object(), run_start=run_start)]
