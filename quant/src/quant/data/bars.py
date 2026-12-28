"""The bar frame shape both roots emit, and the one check that enforces it.

A read names its series at the call site — ``get_data(instrument, kind, cadence,
start, end)`` — so the frame is the contract. ``kind`` selects *which series* a
source serves (adjusted ``bars``, unadjusted ``raw_bars``); it never selects a
different column layout, so there is one shape to validate and one function that
does it.

A source serving a kind this module does not know (a quote feed, an open-interest
series) validates its own frame locally. Qi does not need to describe it.
"""

from __future__ import annotations

import pandas as pd

#: Canonical bar columns, in order. Title-case to match the vendor payloads and
#: the backtest fixtures, so a rename never sits between a feed and a strategy.
BARS_COLUMNS: tuple[str, ...] = ("Open", "High", "Low", "Close", "Volume")


def validate_bars(frame: pd.DataFrame) -> pd.DataFrame:
    """Order a bar frame's canonical columns first, keeping any extras.

    The frame MUST carry every :data:`BARS_COLUMNS` name — a source that drops
    one is broken and raises — and MAY carry any number of additional columns
    after them. Extras ride along in their own order and are never dropped: a
    feed's ``Raw_Close`` (the unadjusted close execution prices in, since signals
    read the adjusted one) and any column a later surface adds both survive
    without an edit here. A superset check rather than an exact match is what
    keeps this function from being the list of every column any source might
    emit.

    A frame already in that shape is returned unchanged, so a read on the
    decision hot path is never a copy.
    """
    missing = [c for c in BARS_COLUMNS if c not in frame.columns]
    if missing:
        raise KeyError(f"bar frame missing canonical columns: {missing}")
    ordered = [*BARS_COLUMNS, *(c for c in frame.columns if c not in BARS_COLUMNS)]
    if tuple(frame.columns) == tuple(ordered):
        return frame
    return frame[ordered]
