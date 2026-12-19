"""Session helpers used by quote-driven strategies."""

from __future__ import annotations

import pandas as pd

from quant.utils.fills import tradable_close_before


def _bars() -> pd.DataFrame:
    index = pd.date_range("2026-01-05 14:30", periods=4, freq="15min")
    return pd.DataFrame(
        {
            "Close": [100.0, 101.0, 102.0, 103.0],
            "Raw_Close": [200.0, 202.0, 204.0, 206.0],
        },
        index=index,
    )


def test_returns_the_last_bar_strictly_before_the_clock() -> None:
    # A bar stamped ``t`` covers ``[t, t+interval)``; at exactly 15:00 the 15:00
    # bar has not completed, so the 14:45 bar is the newest visible close.
    assert tradable_close_before(_bars(), pd.Timestamp("2026-01-05 15:00")) == 202.0
    assert tradable_close_before(_bars(), pd.Timestamp("2026-01-05 15:15")) == 204.0


def test_returns_none_when_no_bar_has_closed() -> None:
    assert tradable_close_before(_bars(), pd.Timestamp("2026-01-05 14:00")) is None


def test_prefers_raw_close_over_adjusted_close() -> None:
    assert tradable_close_before(_bars(), pd.Timestamp("2026-01-05 15:30")) == 206.0
