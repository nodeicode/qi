"""``tradable_close_before``: the spot a decision may anchor on.

A bar stamped *t* covers ``[t, t+interval)``, so the last bar stamped strictly
before a clock is the last one whose close that clock can see. Reading a bar
stamped at or after the clock would price a level the fill could not yet know,
which is why the helper returns ``None`` instead of peeking forward.
"""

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


def test_returns_the_last_close_strictly_before_the_clock() -> None:
    bars = _bars()
    clock = pd.Timestamp("2026-01-05 15:00")  # the 14:45 bar is the last closed
    assert tradable_close_before(bars, clock) == 202.0


def test_refuses_to_read_a_bar_the_clock_cannot_see() -> None:
    bars = _bars()
    # The very first stamp is not closed before itself: no known close, no spot.
    assert tradable_close_before(bars, pd.Timestamp("2026-01-05 14:30")) is None
    assert (
        tradable_close_before(bars.iloc[0:0], pd.Timestamp("2026-01-05 15:00")) is None
    )


def test_prefers_the_raw_close_when_the_frame_carries_it() -> None:
    bars = _bars().drop(columns=["Raw_Close"])
    assert tradable_close_before(bars, pd.Timestamp("2026-01-05 15:00")) == 101.0
