"""Tests for ``SyntheticDataHandler`` — the deterministic offline bars port.

Resolves one ``(feed, start, end)`` through the synthetic provider and asserts
the same contract every bars handler must uphold: the canonical ``BARS_COLUMNS``
shape and a naive-UTC boundary/clock. Guards the demo/notebook provider against
silently drifting from the research-to-live bars parity held by the data port.
"""

from __future__ import annotations

import pandas as pd

from quant.data import BARS_COLUMNS, Feed
from quant.data.synthetic_data_handler import SyntheticDataHandler


def test_bars_shape_and_naive_utc_for_same_window() -> None:
    """The resolved window carries ``BARS_COLUMNS`` in order and naive-UTC stamps."""
    feed = Feed(symbol="SPY", venue="demo", cadence="1d")
    start = pd.Timestamp("2023-06-05")
    end = pd.Timestamp("2023-06-09")
    df = SyntheticDataHandler(days=300).get_data(feed, start, end)

    # The canonical OHLCV shape in canonical order — the parity contract.
    assert list(df.columns) == list(BARS_COLUMNS)
    assert not df.empty
    # Naive-UTC boundary: timestamps carry no tz, matching the decision clock.
    assert df.index.tz is None
    assert df.index[0] == start
    assert df.index[-1] == end
