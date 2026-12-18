"""Quote surface: symbol builder, per-leg quote resolution, missing-leg abort.

Covers the fill-surface primitives: the OCC-style Alpaca symbol formatter, the
at-or-before quote selection (non-positive markers dropped, future quotes never
used, bounded age), the per-leg quote map with its missing-leg abort, and the
Alpaca quote-source adapter over injected data clients. Legs are typed
``OptionInstrument`` objects and the source keys on the instrument — a quote
carries prices only. No network is exercised — the Alpaca clients are fakes, so
CI needs no API key.
"""

from __future__ import annotations

import pandas as pd
import pytest

from quant.data.options import (
    AlpacaQuoteSource,
    CbboQuoteMissingError,
    format_alpaca_symbol,
    resolve_option_quotes,
)
from quant.instruments import EquityInstrument, OptionInstrument, OptionKind


def test_format_alpaca_symbol() -> None:
    """OCC-style Alpaca symbol: TICKER + YYMMDD + C/P + 8-digit strike*1000."""
    sym = format_alpaca_symbol("SPY", 505.0, "2026-03-09", "CALL")
    assert sym == "SPY260309C00505000"
    put = format_alpaca_symbol("SPY", 505.0, "2026-03-09", "PUT")
    assert put == "SPY260309P00505000"
    # YYYYMMDD expiration and integer strikes normalize to the same symbol.
    assert format_alpaca_symbol("spy", 505, "20260309", "C") == "SPY260309C00505000"


def _leg(strike: float, kind: OptionKind) -> OptionInstrument:
    """One typed option leg (SPY, 2026-03-09 expiry)."""
    return OptionInstrument(
        symbol=f"{'C' if kind is OptionKind.CALL else 'P'}{int(strike)}",
        venue="backtest",
        underlying=EquityInstrument(symbol="SPY", venue="backtest"),
        strike=strike,
        expiration="2026-03-09",
        option_kind=kind,
    )


def _leg_rows(bids, asks, stamps) -> pd.DataFrame:
    """A single-leg quote-history frame with bid/ask/mid and naive-UTC timestamps."""
    mids = [(b + a) / 2.0 for b, a in zip(bids, asks, strict=True)]
    return pd.DataFrame({"bid": bids, "ask": asks, "mid": mids, "timestamp": stamps})


class _SyntheticQuoteSource:
    """Deterministic quote source serving per-leg rows keyed by ``(kind, strike)``."""

    def __init__(self, rows: dict[tuple[str, float], pd.DataFrame]) -> None:
        self._rows = rows

    def resolve(
        self, instrument: OptionInstrument, asof: pd.Timestamp | None = None
    ) -> pd.DataFrame:
        del asof
        frame = self._rows.get((instrument.option_kind.value, float(instrument.strike)))
        if frame is None:
            return pd.DataFrame(columns=pd.Index(["bid", "ask", "mid", "timestamp"]))
        return frame


def _quotes(legs, rows, asof: str, **kwargs):
    src = _SyntheticQuoteSource(rows)
    return resolve_option_quotes(legs, pd.Timestamp(asof), quote_source=src, **kwargs)


def test_resolve_quotes_is_keyed_by_the_leg_instrument() -> None:
    """The map is keyed by the typed leg, so callers never re-derive kind/strike."""
    legs = [
        _leg(507.0, OptionKind.CALL),
        _leg(509.0, OptionKind.CALL),
        _leg(496.0, OptionKind.PUT),
        _leg(494.0, OptionKind.PUT),
    ]
    rows = {
        (kind.value, float(strike)): _leg_rows(
            [1.0], [1.5], [pd.Timestamp("2026-03-09 14:15")]
        )
        for kind, strike in (
            (OptionKind.CALL, 507.0),
            (OptionKind.CALL, 509.0),
            (OptionKind.PUT, 496.0),
            (OptionKind.PUT, 494.0),
        )
    }
    quotes = _quotes(legs, rows, "2026-03-09 14:16")
    assert set(quotes) == set(legs)
    assert quotes[legs[0]].bid == pytest.approx(1.0)
    assert quotes[legs[0]].mid == pytest.approx(1.25)


def test_missing_leg_aborts_the_whole_map() -> None:
    """A leg with no usable quote aborts (no partial quote map is returned)."""
    legs = [_leg(507.0, OptionKind.CALL), _leg(509.0, OptionKind.CALL)]
    rows = {
        ("call", 507.0): _leg_rows([1.0], [1.5], [pd.Timestamp("2026-03-09 14:15")])
    }
    with pytest.raises(CbboQuoteMissingError):
        _quotes(legs, rows, "2026-03-09 14:16")


def test_no_source_configured_aborts() -> None:
    """With no quote source configured every leg is unpriced and the fill aborts."""
    with pytest.raises(CbboQuoteMissingError):
        resolve_option_quotes(
            [_leg(507.0, OptionKind.CALL)], pd.Timestamp("2026-03-09 14:16")
        )


def test_at_or_before_prefers_newest_usable() -> None:
    """Non-positive markers are skipped and the newest usable at-or-before row wins."""
    leg = _leg(507.0, OptionKind.CALL)
    rows = {
        ("call", 507.0): _leg_rows(
            [0.0, 1.0, 2.0],
            [0.0, 1.5, 2.5],
            [
                pd.Timestamp("2026-03-09 14:10"),
                pd.Timestamp("2026-03-09 14:15"),
                pd.Timestamp("2026-03-09 14:20"),
            ],
        )
    }
    quote = _quotes([leg], rows, "2026-03-09 14:16")[leg]
    # The 14:10 row is a no-quote marker (bid 0); the 14:20 row is in the future.
    assert quote.bid == pytest.approx(1.0)
    assert quote.mid == pytest.approx(1.25)


def test_future_quotes_never_used() -> None:
    """A future-only leg has no at-or-before row and aborts (no look-ahead)."""
    leg = _leg(507.0, OptionKind.CALL)
    rows = {
        ("call", 507.0): _leg_rows([1.0], [1.5], [pd.Timestamp("2026-03-09 14:20")])
    }
    with pytest.raises(CbboQuoteMissingError):
        _quotes([leg], rows, "2026-03-09 14:16")


def test_max_age_drops_stale_quote() -> None:
    """Quotes older than ``max_age_seconds`` at the fill instant are unusable."""
    leg = _leg(507.0, OptionKind.CALL)
    rows = {
        ("call", 507.0): _leg_rows([1.0], [1.5], [pd.Timestamp("2026-03-09 14:00")])
    }
    with pytest.raises(CbboQuoteMissingError):
        _quotes([leg], rows, "2026-03-09 14:16", max_age_seconds=60)


def test_quote_carries_source_and_ts_used() -> None:
    """Each quote records provenance (source label + exact quote-row timestamp)."""
    leg = _leg(507.0, OptionKind.CALL)
    rows = {
        ("call", 507.0): _leg_rows([1.0], [1.5], [pd.Timestamp("2026-03-09 14:15")])
    }
    quote = _quotes([leg], rows, "2026-03-09 14:16", source="synthetic")[leg]
    assert quote.source == "synthetic"
    assert quote.ts_used == "2026-03-09T14:15:00"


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
    src = AlpacaQuoteSource(client)
    frame = src.resolve(_leg(505.0, OptionKind.CALL))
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
    src = AlpacaQuoteSource(client)
    frame = src.resolve(_leg(505.0, OptionKind.PUT))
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
    src = AlpacaQuoteSource(client)
    assert src.resolve(_leg(505.0, OptionKind.CALL)).empty
