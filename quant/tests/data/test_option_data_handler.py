"""Alpaca-backed option-quote surface: symbol builder, snapshot, missing-leg abort.

Covers the fill-surface pieces ported for real quotes: the OCC-style Alpaca
symbol formatter, the at-or-before quote-selection semantics (non-positive
markers dropped, future quotes never used, bounded age), the canonical
OPTION_QUOTE snapshot builder with its missing-leg abort, and the Alpaca
source adapter over an injected ``OptionHistoricalDataClient``. No network is
exercised — the Alpaca client is a fake, so CI needs no API key.
"""

from __future__ import annotations

import pandas as pd
import pytest

from quant.data.options import (
    AlpacaOptionQuoteSource,
    CbboQuoteMissingError,
    format_alpaca_symbol,
    resolve_cbbo_option_snapshot,
)
from quant.data.subscription import OPTION_QUOTE_COLUMNS


def test_format_alpaca_symbol() -> None:
    """OCC-style Alpaca symbol: TICKER + YYMMDD + C/P + 8-digit strike*1000."""
    sym = format_alpaca_symbol("SPY", 505.0, "2026-03-09", "CALL")
    assert sym == "SPY260309C00505000"
    put = format_alpaca_symbol("SPY", 505.0, "2026-03-09", "PUT")
    assert put == "SPY260309P00505000"
    # YYYYMMDD expiration and integer strikes normalize to the same symbol.
    assert format_alpaca_symbol("spy", 505, "20260309", "C") == "SPY260309C00505000"


class _SyntheticQuoteSource:
    """Deterministic quote source serving per-leg rows keyed by ``(kind, strike)``."""

    def __init__(self, rows: dict[tuple[str, float], pd.DataFrame]) -> None:
        self._rows = rows

    def resolve_rows(
        self, ticker, option_kind, expiry, strike, asof=None
    ) -> pd.DataFrame:
        frame = self._rows.get((option_kind, float(strike)))
        if frame is None:
            return pd.DataFrame(columns=pd.Index(["bid", "ask", "mid", "timestamp"]))
        return frame


def _leg_rows(bids, asks, stamps) -> pd.DataFrame:
    """A single-leg quote-history frame with bid/ask/mid and naive-UTC timestamps."""
    mids = [(b + a) / 2.0 for b, a in zip(bids, asks, strict=True)]
    return pd.DataFrame({"bid": bids, "ask": asks, "mid": mids, "timestamp": stamps})


def test_resolve_snapshot_canonical_shape() -> None:
    """The four legs map to the canonical OPTION_QUOTE frame with bid/ask/mid."""
    legs = [("call", 507.0), ("call", 509.0), ("put", 496.0), ("put", 494.0)]
    src = _SyntheticQuoteSource(
        {
            (k, s): _leg_rows([1.0], [1.5], [pd.Timestamp("2026-03-09 14:15")])
            for (k, s) in legs
        }
    )
    frame = resolve_cbbo_option_snapshot(
        501.0,
        pd.Timestamp("2026-03-09 14:16"),
        "2026-03-09",
        legs,
        ticker="SPY",
        quote_source=src,
    )
    assert list(frame.columns[:8]) == list(OPTION_QUOTE_COLUMNS)
    assert len(frame) == 4
    assert frame["bid"].tolist() == [1.0] * 4
    assert frame["spot"].tolist() == [501.0] * 4
    assert frame["option_kind"].tolist() == ["call", "call", "put", "put"]


def test_missing_leg_aborts_snapshot() -> None:
    """A leg with no usable quote aborts the whole surface (missing-leg abort)."""
    legs = [("call", 507.0), ("call", 509.0)]
    src = _SyntheticQuoteSource(
        {("call", 507.0): _leg_rows([1.0], [1.5], [pd.Timestamp("2026-03-09 14:15")])}
    )
    with pytest.raises(CbboQuoteMissingError):
        resolve_cbbo_option_snapshot(
            501.0,
            pd.Timestamp("2026-03-09 14:16"),
            "2026-03-09",
            legs,
            quote_source=src,
        )


def test_no_source_configured_aborts() -> None:
    """With no quote source configured every leg is unpriced and the fill aborts."""
    with pytest.raises(CbboQuoteMissingError):
        resolve_cbbo_option_snapshot(
            501.0, pd.Timestamp("2026-03-09 14:16"), "2026-03-09", [("call", 507.0)]
        )


def test_at_or_before_prefers_newest_usable() -> None:
    """Non-positive markers are skipped and the newest usable at-or-before row wins."""
    rows = _leg_rows(
        [0.0, 1.0, 2.0],
        [0.0, 1.5, 2.5],
        [
            pd.Timestamp("2026-03-09 14:10"),
            pd.Timestamp("2026-03-09 14:15"),
            pd.Timestamp("2026-03-09 14:20"),
        ],
    )
    src = _SyntheticQuoteSource({("call", 507.0): rows})
    frame = resolve_cbbo_option_snapshot(
        501.0,
        pd.Timestamp("2026-03-09 14:16"),
        "2026-03-09",
        [("call", 507.0)],
        quote_source=src,
    )
    # The 14:10 row is a no-quote marker (bid 0); the 14:20 row is in the future;
    # only the 14:15 row prices the leg.
    assert len(frame) == 1
    assert frame.iloc[0]["bid"] == pytest.approx(1.0)
    assert frame.iloc[0]["mid"] == pytest.approx(1.25)


def test_future_quotes_never_used() -> None:
    """A future-only leg has no at-or-before row and aborts (no look-ahead)."""
    src = _SyntheticQuoteSource(
        {("call", 507.0): _leg_rows([1.0], [1.5], [pd.Timestamp("2026-03-09 14:20")])}
    )
    with pytest.raises(CbboQuoteMissingError):
        resolve_cbbo_option_snapshot(
            501.0,
            pd.Timestamp("2026-03-09 14:16"),
            "2026-03-09",
            [("call", 507.0)],
            quote_source=src,
        )


def test_max_age_drops_stale_quote() -> None:
    """Quotes older than ``max_age_seconds`` at the fill instant are unusable."""
    src = _SyntheticQuoteSource(
        {("call", 507.0): _leg_rows([1.0], [1.5], [pd.Timestamp("2026-03-09 14:00")])}
    )
    with pytest.raises(CbboQuoteMissingError):
        resolve_cbbo_option_snapshot(
            501.0,
            pd.Timestamp("2026-03-09 14:16"),
            "2026-03-09",
            [("call", 507.0)],
            quote_source=src,
            max_age_seconds=60,
        )


def test_snapshot_carries_source_and_ts_used() -> None:
    """The snapshot records provenance (source label + exact quote-row timestamp)."""
    src = _SyntheticQuoteSource(
        {("call", 507.0): _leg_rows([1.0], [1.5], [pd.Timestamp("2026-03-09 14:15")])}
    )
    frame = resolve_cbbo_option_snapshot(
        501.0,
        pd.Timestamp("2026-03-09 14:16"),
        "2026-03-09",
        [("call", 507.0)],
        quote_source=src,
        source="synthetic",
    )
    assert frame["source"].tolist() == ["synthetic"]
    assert frame["ts_used"].tolist() == ["2026-03-09T14:15:00"]


class _FakeQuote:
    def __init__(self, bid: float, ask: float, ts) -> None:
        self.bid_price = bid
        self.ask_price = ask
        self.timestamp = ts


class _FakeSnapshot:
    def __init__(self, latest_quote) -> None:
        self.latest_quote = latest_quote


class _FakeOptionClient:
    """Fake ``OptionHistoricalDataClient`` answering from pre-built quote/snapshot maps."""

    def __init__(self, quotes=None, snapshots=None) -> None:
        self._quotes = quotes if quotes is not None else {}
        self._snapshots = snapshots if snapshots is not None else {}

    def get_option_latest_quote(self, req):
        return self._quotes

    def get_option_snapshot(self, req):
        return self._snapshots


def test_alpaca_source_resolves_latest_quote() -> None:
    """The Alpaca source maps a latest-quote's bid/ask into a single usable row."""
    client = _FakeOptionClient(
        {
            "SPY260309C00505000": _FakeQuote(
                1.0, 1.5, pd.Timestamp("2026-03-09 14:15", tz="UTC")
            )
        }
    )
    src = AlpacaOptionQuoteSource(client)
    frame = src.resolve_rows("SPY", "call", "2026-03-09", 505.0)
    assert len(frame) == 1
    assert frame.iloc[0]["bid"] == pytest.approx(1.0)
    assert frame.iloc[0]["ask"] == pytest.approx(1.5)
    assert frame.iloc[0]["mid"] == pytest.approx(1.25)


def test_alpaca_source_falls_back_to_snapshot() -> None:
    """The snapshot's latest quote fills in when the latest-quote endpoint is empty."""
    client = _FakeOptionClient(
        {},
        {
            "SPY260309P00505000": _FakeSnapshot(
                _FakeQuote(1.2, 1.3, pd.Timestamp("2026-03-09 14:15", tz="UTC"))
            )
        },
    )
    src = AlpacaOptionQuoteSource(client)
    frame = src.resolve_rows("SPY", "put", "2026-03-09", 505.0)
    assert frame.iloc[0]["bid"] == pytest.approx(1.2)
    assert frame.iloc[0]["mid"] == pytest.approx(1.25)


def test_alpaca_source_nonpositive_quote_yields_empty() -> None:
    """A no-quote marker (non-positive bid/ask) yields no usable rows."""
    client = _FakeOptionClient(
        {
            "SPY260309C00505000": _FakeQuote(
                -1.0, -1.0, pd.Timestamp("2026-03-09 14:15", tz="UTC")
            )
        }
    )
    src = AlpacaOptionQuoteSource(client)
    assert src.resolve_rows("SPY", "call", "2026-03-09", 505.0).empty
