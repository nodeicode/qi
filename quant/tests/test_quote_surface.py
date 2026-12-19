"""The generic quote surface: row shape, at-or-before selection, and resolve."""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from quant.data.quotes import (
    QUOTE_COLUMNS,
    QuoteMissingError,
    empty_quote_frame,
    newest_quote,
    resolve_quotes,
)
from quant.instruments import EquityInstrument, OptionInstrument, OptionKind

_UNDERLYING = EquityInstrument(symbol="SPY", venue="backtest")
_LEG = OptionInstrument(
    symbol="C500",
    venue="backtest",
    underlying=_UNDERLYING,
    strike=500.0,
    expiration="2026-01-16",
    option_kind=OptionKind.CALL,
    multiplier=100.0,
)


def _frame(rows: list[tuple[str, float, float]]) -> pd.DataFrame:
    return pd.DataFrame(
        [
            {"bid": bid, "ask": ask, "mid": (bid + ask) / 2.0, "timestamp": ts}
            for ts, bid, ask in rows
        ],
        columns=pd.Index(list(QUOTE_COLUMNS)),
    )


class _Source:
    """A fixed-frame source keyed by instrument symbol."""

    def __init__(self, frames: dict[str, pd.DataFrame]) -> None:
        self.frames = frames

    def resolve(self, instrument, asof):
        del asof
        return self.frames.get(instrument.symbol, empty_quote_frame())


def test_selects_newest_at_or_before_and_skips_future() -> None:
    frame = _frame(
        [
            ("2026-01-05 14:00", 1.0, 1.2),
            ("2026-01-05 14:15", 1.1, 1.3),
            ("2026-01-05 14:30", 1.2, 1.4),
        ]
    )
    quote = newest_quote(frame, pd.Timestamp("2026-01-05 14:20"))
    assert quote is not None
    assert quote.bid == pytest.approx(1.1)
    assert quote.ask == pytest.approx(1.3)
    assert quote.mid == pytest.approx(1.2)


def test_skips_non_positive_rows() -> None:
    frame = _frame(
        [
            ("2026-01-05 14:00", 1.0, 1.2),
            ("2026-01-05 14:15", -1.0, -1.0),
        ]
    )
    quote = newest_quote(frame, pd.Timestamp("2026-01-05 14:20"))
    assert quote is not None and quote.bid == pytest.approx(1.0)


def test_age_bound_turns_a_stale_row_into_a_miss() -> None:
    frame = _frame([("2026-01-05 14:00", 1.0, 1.2)])
    asof = pd.Timestamp("2026-01-05 14:10")
    assert newest_quote(frame, asof, max_age_seconds=900) is not None
    assert newest_quote(frame, asof, max_age_seconds=60) is None


def test_out_of_order_rows_still_select_the_newest_usable() -> None:
    frame = _frame(
        [
            ("2026-01-05 14:30", 1.2, 1.4),
            ("2026-01-05 14:00", 1.0, 1.2),
        ]
    )
    quote = newest_quote(frame, pd.Timestamp("2026-01-05 14:20"))
    assert quote is not None and quote.bid == pytest.approx(1.0)


def test_resolve_is_all_or_nothing() -> None:
    source = _Source({"C500": _frame([("2026-01-05 14:00", 1.0, 1.2)])})
    quotes = resolve_quotes(
        [_LEG], pd.Timestamp("2026-01-05 14:20"), quote_source=source
    )
    assert quotes[_LEG].mid == pytest.approx(1.1)


def test_resolve_raises_when_a_leg_is_missing() -> None:
    source = _Source({})
    with pytest.raises(QuoteMissingError):
        resolve_quotes([_LEG], pd.Timestamp("2026-01-05 14:20"), quote_source=source)


def test_empty_frame_carries_canonical_columns() -> None:
    assert tuple(empty_quote_frame().columns) == QUOTE_COLUMNS
    assert np.asarray(empty_quote_frame()).shape == (0, len(QUOTE_COLUMNS))
