"""DST regression tests for the canonical entry/fill clock.

Guards the end-to-end invariant: an entry/signal wall at a fixed ET time
must map to the correct naive-UTC stamp across the US DST boundary.

* ``utils.time.et_wall_to_utc_naive`` — pure ET-wall → naive-UTC mapping
  (10:15 ET → 14:15 UTC EDT / 15:15 UTC EST).
* ``utils.fills.calculate_fill_time`` — the backtest fill clock
  (``T + I + DATA_DELAY``) on the 09:45 ET signal bar → 10:15 ET fill:
  13:45 → 14:15 UTC (EDT) and 14:45 → 15:15 UTC (EST).
"""

from __future__ import annotations

import datetime

import pandas as pd
import pytest

from quant.utils.fills import calculate_fill_time
from quant.utils.time import (
    et_wall_to_utc_naive,
    is_session_eod_bar_utc,
    session_et_date,
    session_et_time,
)

# US DST boundaries in 2023: starts Mar 12 02:00, ends Nov 05 02:00.
_EST_DATE = datetime.date(2023, 1, 10)
_EDT_DATE = datetime.date(2023, 6, 1)
_DST_START_PRE = datetime.date(2023, 3, 10)  # EST
_DST_START_POST = datetime.date(2023, 3, 13)  # EDT
_DST_END_PRE = datetime.date(2023, 11, 3)  # EDT
_DST_END_POST = datetime.date(2023, 11, 6)  # EST


@pytest.mark.parametrize(
    ("day", "expected_utc"),
    [
        (_EST_DATE, "2023-01-10 15:15:00"),  # 10:15 ET = 15:15 UTC (EST)
        (_EDT_DATE, "2023-06-01 14:15:00"),  # 10:15 ET = 14:15 UTC (EDT)
        (_DST_START_PRE, "2023-03-10 15:15:00"),
        (_DST_START_POST, "2023-03-13 14:15:00"),
        (_DST_END_PRE, "2023-11-03 14:15:00"),
        (_DST_END_POST, "2023-11-06 15:15:00"),
    ],
)
def test_et_wall_to_utc_naive_across_dst(day, expected_utc):
    out = et_wall_to_utc_naive(day, hour=10, minute=15)
    assert out == pd.Timestamp(expected_utc)
    assert out.tzinfo is None  # canonical naive-UTC


@pytest.mark.parametrize(
    ("bar_open_utc", "expected_fill_utc"),
    [
        # 09:45 ET signal bar, 15m interval, DATA_DELAY=15 → fill 10:15 ET.
        ("2023-01-10 14:45:00", "2023-01-10 15:15:00"),  # EST
        ("2023-06-01 13:45:00", "2023-06-01 14:15:00"),  # EDT
        ("2023-03-10 14:45:00", "2023-03-10 15:15:00"),
        ("2023-03-13 13:45:00", "2023-03-13 14:15:00"),
        ("2023-11-03 13:45:00", "2023-11-03 14:15:00"),
        ("2023-11-06 14:45:00", "2023-11-06 15:15:00"),
    ],
)
def test_calculate_fill_time_across_dst(bar_open_utc, expected_fill_utc):
    out = calculate_fill_time(pd.Timestamp(bar_open_utc), "15m", 15)
    assert out == pd.Timestamp(expected_fill_utc)
    assert out.tzinfo is None


def test_calculate_fill_time_no_delay_is_entry_time():
    out = calculate_fill_time(pd.Timestamp("2023-06-01 13:45:00"), "15m", 0)
    assert out == pd.Timestamp("2023-06-01 14:00:00")
    assert out.tzinfo is None


# ── ET session clock (session_et_time / session_et_date) ─────────────────────


@pytest.mark.parametrize(
    ("utc_naive", "expected_hhmm", "expected_date"),
    [
        ("2023-01-10 15:15:00", (10, 15), datetime.date(2023, 1, 10)),  # EST
        ("2023-06-01 14:15:00", (10, 15), datetime.date(2023, 6, 1)),  # EDT
        # 04:30 UTC the next day is 23:30 ET EST — the session date is the
        # prior ET date.
        ("2023-01-11 04:30:00", (23, 30), datetime.date(2023, 1, 10)),
        ("2023-03-10 15:15:00", (10, 15), datetime.date(2023, 3, 10)),
        ("2023-03-13 14:15:00", (10, 15), datetime.date(2023, 3, 13)),
        ("2023-11-03 14:15:00", (10, 15), datetime.date(2023, 11, 3)),
        ("2023-11-06 15:15:00", (10, 15), datetime.date(2023, 11, 6)),
    ],
)
def test_session_et_time_across_dst(utc_naive, expected_hhmm, expected_date):
    """A naive-UTC stamp maps to the same ET wall clock on every DST side.

    The naive-UTC convention is validated against the canonical
    ``et_wall_to_utc_naive``-generated stamps used by the backtest fill clock,
    pinning that the session ET hour/minute and the tz-naive ET session date
    are correct on both sides of each transition.
    """
    hh, mm, et_date = session_et_time(pd.Timestamp(utc_naive))
    assert (hh, mm) == expected_hhmm
    assert et_date.tzinfo is None  # ET session date is tz-naive
    assert et_date.date() == expected_date
    assert session_et_date(pd.Timestamp(utc_naive)) == expected_date.isoformat()


def test_session_et_time_accepts_tz_aware_stamps():
    """A tz-aware stamp is converted to ET, not re-localized as if naive-UTC."""
    aware = pd.Timestamp("2023-06-01 14:15:00", tz="UTC")
    hh, mm, et_date = session_et_time(aware)
    assert (hh, mm) == (10, 15)
    assert et_date.date() == datetime.date(2023, 6, 1)


# ── EOD session boundary (is_session_eod_bar_utc) ────────────────────────────


@pytest.mark.parametrize("day", [_EST_DATE, _EDT_DATE])
@pytest.mark.parametrize(
    ("et_hhmm", "expected"),
    [
        (1530, True),  # 15:30 ET — the final 15m bar starts here
        (1531, True),
        (1545, True),
        (1600, True),
        (1515, False),  # 15:15 ET — still mid-session
        (930, False),
    ],
)
def test_is_session_eod_bar_utc_boundary_across_dst(day, et_hhmm, expected):
    """The EOD gate fires at/after 15:30 ET on both DST sides."""
    hh, mm = divmod(et_hhmm, 100)
    stamp = et_wall_to_utc_naive(day, hour=hh, minute=mm)
    assert is_session_eod_bar_utc(stamp) is expected
