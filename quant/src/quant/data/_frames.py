"""Deterministic decision-frame replay for the offline bar sources.

A feed turns a settled-bar series into decision frames: one item per settled
bar, ascending, so a consumer decides the moment a bar arrives instead of
walking a timeline and re-reading a window to discover that something closed.
The backtest replay source and the synthetic fixture serve the same rule over
the frames they already hold — a recorded run must preview the live feed — so
the walk and its closed-bar slicing live here rather than being re-derived in
each source.

Each item is ``(frame, stamp)``. ``stamp`` is the event's decision instant: the
open stamp of the bar whose settlement triggered the frame — the instant a
decision, its session gate and its fill clock are keyed on. ``frame`` is the
source's bounded read of ``[closed - lookback, closed]``, where ``closed`` is
:func:`quant.utils.time.closed_bar_asof` of the event's stamp and the window is
trimmed to the bars that had closed by then. That is the same closed-bar rule
the handlers' bounded reads apply, so a fed frame and a pulled frame cannot
disagree about which bars were closed.

A frame's right edge therefore legitimately trails its ``stamp``: the handler
trims to the last closed bar, it does not invent the still-open one. An early
event can even precede every bar the source holds, and its frame is then empty
— legal, never indexed into.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

import pandas as pd

from quant.data._times import parse_naive_utc
from quant.utils.time import DAILY_BAR_INTERVAL, closed_bar_asof


async def replay_frames(
    frame: pd.DataFrame,
    cadence: str,
    *,
    lookback: pd.Timedelta | None,
    since: pd.Timestamp | str | None,
) -> AsyncIterator[tuple[pd.DataFrame, pd.Timestamp]]:
    """Yield one ``(frame, stamp)`` item per settled bar, ascending by time.

    ``frame`` is the source's resident series. An event is a stamp at or after
    ``since`` (every served stamp when ``since`` is ``None``). The item's
    ``stamp`` is that event's decision instant; its frame ends at the last bar
    that had closed as of the stamp and carries ``lookback`` of history;
    without a lookback it starts at ``since`` (or the first served stamp), so a
    caller that asks for the whole span gets it rather than a silent trim.

    The generator owns no clock and waits on nothing: the series is already in
    hand, so replay timing is the consumer's decision cadence.
    """
    if frame.empty:
        return
    origin = pd.Timestamp(since) if since is not None else pd.Timestamp(frame.index[0])
    for stamp in frame.index:
        stamp = pd.Timestamp(stamp)
        if since is not None and stamp < origin:
            continue
        closed = closed_bar_asof(stamp, cadence)
        start = closed - lookback if lookback is not None else origin
        yield closed_window(frame, start, closed, cadence), stamp


def closed_window(
    frame: pd.DataFrame, start: pd.Timestamp, closed: pd.Timestamp, cadence: str
) -> pd.DataFrame:
    """Slice ``[start, closed]`` and drop the bars not closed by ``closed``.

    Intraday bars close on their own boundary, so the slice stops at
    :func:`closed_bar_asof` of the read bound. A daily bar is still forming
    until its session's 16:00 ET close, so a truncating read excludes the
    bar dated by the read bound unless the slice holds only that one bar.
    The bounds are aligned to a tz-aware index locally, without converting the
    data itself.
    """
    start_t, end_t = parse_naive_utc(start, closed)
    index_tz = getattr(frame.index, "tz", None)
    if index_tz is not None:
        start_t = start_t.tz_localize(index_tz)
        end_t = end_t.tz_localize(index_tz)

    index = pd.DatetimeIndex(frame.index)
    left = int(index.searchsorted(start_t, side="left"))
    right = int(index.searchsorted(end_t, side="right"))
    out = frame.iloc[left:right]
    if out.empty:
        return out

    if cadence == DAILY_BAR_INTERVAL:
        if len(out) < 2:
            return out
        last_stamp = pd.Timestamp(out.index[-1])
        last_day = (
            last_stamp.tz_convert("America/New_York").date()
            if last_stamp.tzinfo is not None
            else last_stamp.date()
        )
        end_day = end_t.tz_convert("America/New_York") if end_t.tzinfo else end_t
        if last_day == end_day.date() and end_day.hour < 16:
            return out.iloc[:-1]
        return out

    last_closed = closed_bar_asof(end_t, cadence)
    if index_tz is None and last_closed.tz is not None:
        last_closed = last_closed.tz_localize(None)
    elif index_tz is not None and last_closed.tz is None:
        last_closed = last_closed.tz_localize(index_tz)
    elif index_tz is not None and last_closed.tz is not None:
        last_closed = last_closed.tz_convert(index_tz)
    return out.iloc[: out.index.searchsorted(last_closed, side="right")]
