"""Deterministic, offline bar source for demos and notebooks.

``SyntheticDataHandler`` is a self-contained bar source that needs no network
and no API keys: it generates an oscillating equity series so a MA-cross style
strategy actually crosses its windows and produces signals. It is the keyless
way to stand up a backtest or a quick research notebook against a live-looking
bar stream without wiring in a broker.

The series mirrors the canonical backtest fixtures: tz-naive UTC business-day
bars. ``get_data`` pulls a ``[start, end]`` slice for research; ``feed`` pushes
one ``(frame, stamp)`` decision item per settled bar for a decision loop.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import numpy as np
import pandas as pd

from quant.data._frames import replay_frames
from quant.data._times import parse_naive_utc
from quant.data.bars import validate_bars


class SyntheticDataHandler:
    """Deterministic, offline bar source (no network, no keys)."""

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

    #: The series this fixture can answer.
    kinds: tuple[str, ...] = ("bars",)

    def get_data(
        self,
        instrument,
        kind: str,
        cadence: str,
        start,
        end,
        *,
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """Fulfill one ``bars`` read over ``[start, end]``.

        The synthetic series is a single daily business-day frame, so a ``bars``
        subscription serves the ``[start, end]`` window of that frame with the
        canonical bar shape and naive-UTC normalization — the same typed shape
        the backtest root and the live handler emit.
        """
        if kind not in self.kinds:
            raise ValueError(f"SyntheticDataHandler serves {self.kinds}, got {kind!r}")
        # Canonicalize the caller's bounds the same way the live handler does:
        # a naive index compared against tz-aware caller bounds would raise
        # (or, worse, silently mis-slice) instead of slicing the window.
        s, e = parse_naive_utc(start, end)
        window = self._df.loc[(self._df.index >= s) & (self._df.index <= e)]
        return validate_bars(window)

    async def feed(
        self,
        instrument,
        kind: str,
        cadence: str,
        *,
        lookback: pd.Timedelta | None = None,
        since: pd.Timestamp | str | None = None,
    ) -> AsyncIterator[tuple[pd.DataFrame, pd.Timestamp]]:
        """Replay the fixture as one decision item per settled bar.

        Items arrive in ascending time order as ``(frame, stamp)``: ``stamp`` is
        the event's decision instant — the open stamp of the bar whose
        settlement triggered it — and ``frame`` is the closed slice of
        ``[closed - lookback, closed]``, where ``closed`` is
        :func:`quant.utils.time.closed_bar_asof` of that stamp, so the frame's
        right edge trails the stamp by the closed-bar rule. The first frame
        already carries the trailing window a consumer would otherwise warm up
        with, so it needs no separate history read. The rule is the one the
        backtest replay applies, so both offline feeds hand over identical
        items for the same series. ``since`` bounds the events (bars before it
        are lookback only); a frame carries ``lookback`` of history, or
        everything from ``since`` when no lookback is given. An event that
        precedes every bar the fixture holds yields an empty frame, which a
        consumer must not index into. The fixture is in memory, so replay waits
        on nothing.

        A ``kind`` this source cannot answer raises rather than yielding an
        empty series, matching the loud read failure. ``instrument`` is accepted
        for call-shape parity with the other handlers; the fixture is one series
        whatever the symbol.
        """
        if kind not in self.kinds:
            raise ValueError(f"SyntheticDataHandler serves {self.kinds}, got {kind!r}")
        async for window, stamp in replay_frames(
            self._df, cadence, lookback=lookback, since=since
        ):
            yield window, stamp
