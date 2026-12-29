"""A strategy owns the data source its host injects.

The venue serves no market data, so every read a strategy makes goes through
``self.data`` — the concrete handler its host injects. These tests pin the two
halves of that wiring: the constructor accepts a handler and ``fetch`` awaits
its feed, and a strategy that reads without one fails loudly instead of
silently deciding on nothing.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator

import pandas as pd
import pytest

from quant.strategies.example_equity.strategy import (
    ExampleEquityConfig,
    ExampleEquityStrategy,
)


class _RecordedSource:
    """Feeds a fixed 1h bar series and records every feed call it serves."""

    kinds: tuple[str, ...] = ("bars",)

    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame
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
        assert kind in self.kinds, f"serves {self.kinds}, got {kind!r}"
        self.feeds.append(
            {
                "instrument": instrument,
                "kind": kind,
                "cadence": cadence,
                "lookback": lookback,
                "since": since,
            }
        )
        for stamp in self._frame.index:
            if since is not None and stamp < pd.Timestamp(since):
                continue
            yield self._frame, stamp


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


def test_strategy_receives_its_source_and_fetch_awaits_its_feed() -> None:
    """The injected source is stored on the strategy and ``fetch`` awaits it."""
    frame = _bars()
    source = _RecordedSource(frame)
    cfg = ExampleEquityConfig()
    strategy = ExampleEquityStrategy(cfg, data=source)
    run_start = frame.index[4]

    assert strategy.data is source

    delivered = asyncio.run(_gather(strategy, run_start=run_start))

    assert delivered, "fetch must yield a frame per settled bar the source feeds"
    # One feed call for the whole pass: the handler owns the schedule, the
    # cadence, the history seeding and the closed-bar window.
    assert len(source.feeds) == 1
    call = source.feeds[0]
    assert call["instrument"] is cfg.instruments[0]
    assert call["kind"] == "bars"
    assert call["cadence"] == "1h"
    assert call["since"] == run_start
    assert call["lookback"] == pd.Timedelta(days=cfg.BARS_LOOKBACK_DAYS)
    # One ``Delivered`` per fed item, in ascending order, stamped with the
    # item's event instant and carrying the frame verbatim.
    assert [d.now for d in delivered] == list(frame.index[4:])
    assert all(d.cadence == "1h" for d in delivered)
    assert all(d.data is frame for d in delivered)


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
