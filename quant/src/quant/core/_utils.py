"""
Engine leaf helpers (strategy-dataflow).

Small, dependency-leaf helpers shared across the engine/live layers. Decisions,
sizing, and risk exits are owned by the author body, which reads typed
instruments + the injected Portfolio; these helpers carry only the
engine-internal bookkeeping the shared decision path needs.

* ``tick_dispatch_ns`` / ``set_tick_dispatch_ns`` — the host's dispatch-jitter
  context read by the monitor plane.
* ``_trim_incomplete_daily_bar`` — the backtest data handler's daily-closure
  trim.
"""

from __future__ import annotations

import contextvars

import pandas as pd

# Dispatch-jitter context (loop → pool → worker start), set by the host that
# supervises the run and read by the monitor plane, so a host's own worker
# wrapper never has to reach into engine internals.
_tick_dispatch_ctx: contextvars.ContextVar[int] = contextvars.ContextVar(
    "tick_dispatch_ns", default=0
)


def tick_dispatch_ns() -> int:
    """Return the current thread's strategy dispatch wait (ns) or 0."""
    return _tick_dispatch_ctx.get()


def set_tick_dispatch_ns(value: int) -> None:
    """Set the dispatch wait for the calling thread (a host's worker wrapper)."""
    _tick_dispatch_ctx.set(max(0, int(value)))


def _trim_incomplete_daily_bar(df: pd.DataFrame, end_dt: pd.Timestamp) -> pd.DataFrame:
    """Drop the trailing daily bar when the query stops before 4 PM ET.

    Alpaca daily bars use the same timestamp every day, so we decide from the
    query end time, not from the bar timestamp itself.
    """
    if df.empty or len(df) < 2:
        return df

    last_bar_ts = pd.Timestamp(df.index[-1])

    if last_bar_ts.tzinfo is not None:
        last_bar_date = last_bar_ts.tz_convert("America/New_York").date()
    else:
        last_bar_date = last_bar_ts.date()

    end_ts = pd.Timestamp(end_dt)
    if end_ts.tzinfo is not None:
        end_et = end_ts.tz_convert("America/New_York")
    else:
        end_et = end_ts

    # Before the regular close, the last daily bar may still be changing.
    if last_bar_date == end_et.date() and end_et.hour < 16:
        return df.iloc[:-1]

    return df
