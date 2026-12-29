"""The data port — the one read contract a strategy's source must satisfy.

A read names its series at the call site — ``get_data(instrument, kind,
cadence, start, end)`` — because only the caller knows what it wants; nothing
is declared up front. ``kinds`` is the vocabulary a source can answer, and a
read for a kind outside it raises rather than returning an empty frame. Every
returned frame carries the canonical bar columns first and naive-UTC
timestamps, so a source that serves a mis-shaped frame fails loudly instead of
silently risking backtest/live drift.

The port lives in ``quant.data`` because the data leaf owns the read contract;
the venue is identity, session, account and execution only, and never brokers
or holds a data source.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol, runtime_checkable

if TYPE_CHECKING:
    import pandas as pd

    from quant.instruments.base import Instrument


@runtime_checkable
class DataSourceProtocol(Protocol):
    """The single data seam a strategy's source (or its handler) implements.

    ``kinds`` is the vocabulary the source answers; ``get_data`` fulfils one
    named read. There is no ticker-based spelling to guess between, and
    ``adjustment`` is not a read parameter — unadjusted bars are the
    ``raw_bars`` kind.
    """

    kinds: tuple[str, ...]

    def get_data(
        self,
        instrument: Instrument,
        kind: str,
        cadence: str,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        use_cache: bool = True,
    ) -> pd.DataFrame:
        raise NotImplementedError
