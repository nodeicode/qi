"""The one Alpaca option-quote surface for the data layer.

One module, one front door: the canonical per-leg ``OPTION_QUOTE`` snapshot a
fill prices against (``resolve_cbbo_option_snapshot``), the OCC-style Alpaca
option symbol builder (``format_alpaca_symbol``), and the Alpaca-backed quote
source (``AlpacaOptionQuoteSource``) that reads a leg's consolidated two-sided
quote from ``OptionHistoricalDataClient`` — the venue-owned data handler
already authenticates and injects that client.

Quote *selection* (usable rows only, newest at-or-before the fill instant,
bounded age) is pure pandas over an injectable row frame, so the backtest
path can serve any deterministic quote history and tests run offline with
synthetic rows; the shipped Alpaca source is a thin adapter over the venue's
option client.

There is deliberately no synthetic / model-price path: every fill — entry and
exit alike — must price from a real quote row, and a leg the surface cannot
price aborts the fill (``CbboQuoteMissingError``), exactly like the reference
executor's missing-leg abort. Nothing here imports the terminal
``quant.backtest`` / ``quant.strategies`` packages.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Protocol

import pandas as pd

from quant.data.subscription import OPTION_QUOTE_COLUMNS

logger = logging.getLogger(__name__)
logging.getLogger(__name__).addHandler(logging.NullHandler())

# Canonical per-leg quote-row shape a source returns: two-sided premiums plus
# the quote's timestamp (tz-aware UTC). ``resolve_cbbo_option_snapshot`` selects
# against this exact surface; an empty frame means the leg has no quote.
_QUOTE_ROW_COLUMNS: tuple[str, ...] = ("bid", "ask", "mid", "timestamp")


class CbboQuoteMissingError(ValueError):
    """A required consolidated best bid/offer quote row is missing for a leg.

    Raised by :func:`resolve_cbbo_option_snapshot` when no quote source is
    configured or a leg has no usable at-or-before row — the missing-leg
    abort. A fill the surface cannot price cannot materialize, so there is no
    fallback quote of any kind.
    """


class OptionQuoteSource(Protocol):
    """A leg-quote provider the snapshot builder prices fills against.

    Resolves one ``(ticker, option_kind, expiry, strike)`` leg to a
    ``[bid, ask, mid, timestamp]`` frame (tz-aware UTC timestamps); an empty
    frame means that leg has no usable quote. Deterministic sources
    (pre-fetched history, test fixtures) serve the backtest path; the shipped
    :class:`AlpacaOptionQuoteSource` serves the live venue path.
    """

    def resolve_rows(
        self,
        ticker: str,
        option_kind: str,
        expiry: str,
        strike: float,
        asof: pd.Timestamp,
    ) -> pd.DataFrame:
        """Return usable quote rows for one leg at/around *asof* (possibly empty)."""
        ...


def _ensure_utc(value) -> pd.Timestamp:
    """Normalize a fill bound to tz-aware UTC (naive means naive-UTC)."""
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def _nearest_quote_at_or_before(
    frame: pd.DataFrame,
    fill_time_utc: pd.Timestamp,
    *,
    max_age_seconds: float | None = None,
) -> dict[str, object] | None:
    """Pick the fill-time quote row for one leg (at-or-before selection).

    Rows with non-positive bid or ask (the provider's ``-1.0`` "no quote"
    markers on thin contracts) can never price a fill and are skipped.
    At-or-before selection is execution semantics — a live fill cannot consume
    a quote that has not occurred yet, and future quotes are never read.
    ``max_age_seconds`` bounds how old a row may be at the fill instant (rows
    older than the cap are treated as unusable, exactly like a cache miss).
    Returns ``bid/ask/mid`` plus ``ts_used`` (the row's naive-UTC timestamp) or
    ``None`` when no usable row exists.
    """
    if frame is None or frame.empty:
        return None
    if not set(_QUOTE_ROW_COLUMNS).issubset(frame.columns):
        return None
    valid = frame[(frame["bid"] > 0.0) & (frame["ask"] > 0.0)]
    if valid.empty:
        return None
    ts = pd.to_datetime(valid["timestamp"], utc=True)
    fill = pd.Timestamp(fill_time_utc)
    if fill.tzinfo is None:
        fill = fill.tz_localize("UTC")
    before = valid[ts <= fill]
    if before.empty:
        return None
    row = before.iloc[-1]
    row_ts = pd.to_datetime(row["timestamp"], utc=True)
    if max_age_seconds is not None:
        age = float((fill - row_ts).total_seconds())
        if age > float(max_age_seconds):
            return None
    return {
        "bid": float(row["bid"]),
        "ask": float(row["ask"]),
        "mid": float(row["mid"]),
        "ts_used": pd.Timestamp(row_ts).tz_localize(None).isoformat(),
    }


def resolve_cbbo_option_snapshot(
    spot: float,
    asof: pd.Timestamp,
    expiry: str,
    legs: Iterable[tuple[str, float]],
    *,
    ticker: str = "SPY",
    quote_source: OptionQuoteSource | None = None,
    max_age_seconds: float | None = None,
    source: str = "alpaca",
) -> pd.DataFrame:
    """Real-quote OPTION_QUOTE snapshot per leg — every leg must price.

    For each ``(option_kind, strike)`` leg the ``quote_source`` resolves the
    leg's quote rows and the row nearest ``asof`` is returned: the newest
    usable row at-or-before the fill instant (see ``_nearest_quote_at_or_before``),
    optionally bounded by ``max_age_seconds`` — the reference ``prefetch_ic_cbbo``
    selection, including its treatment of stale rows as misses.

    When no source is configured (``quote_source is None``) or any leg has no
    usable at-or-before row, a :class:`CbboQuoteMissingError` is raised so the
    caller can abort the fill. Future quotes are never used. Returns the
    canonical ``OPTION_QUOTE_COLUMNS`` frame plus per-row ``source`` (the quote
    surface label, default ``"alpaca"``) and ``ts_used`` (naive-UTC quote-row
    timestamp) so callers can log exactly which quote row priced each leg.
    """
    fill_utc = _ensure_utc(asof)
    quotes: dict[tuple[str, float], dict[str, object]] = {}
    if quote_source is not None:
        for kind, strike in legs:
            rows = quote_source.resolve_rows(
                ticker, kind, expiry, float(strike), fill_utc
            )
            quote = _nearest_quote_at_or_before(
                rows, fill_utc, max_age_seconds=max_age_seconds
            )
            if quote is not None:
                quotes[(kind, float(strike))] = quote
    missing = [
        (kind, float(strike))
        for kind, strike in legs
        if (kind, float(strike)) not in quotes
    ]
    if missing:
        raise CbboQuoteMissingError(
            f"legs without a usable quote at/before {asof}: {missing}"
        )
    rows: list[dict[str, object]] = []
    for kind, strike in legs:
        quote = quotes[(kind, float(strike))]
        rows.append(
            {
                "asof": pd.Timestamp(fill_utc.tz_localize(None)),
                "expiry": expiry,
                "strike": float(strike),
                "option_kind": kind,
                "bid": quote["bid"],
                "ask": quote["ask"],
                "mid": quote["mid"],
                "spot": spot,
            }
        )
    frame = pd.DataFrame(rows, columns=pd.Index(list(OPTION_QUOTE_COLUMNS)))
    # Diagnostics beyond the canonical OPTION_QUOTE_COLUMNS shape: every leg
    # priced from the same real-quote surface and the exact quote-row timestamp
    # used (consumers slice by columns, so the extras are harmless).
    frame["source"] = source
    frame["ts_used"] = [quotes[(k, float(s))].get("ts_used") for k, s in legs]
    return frame


def format_alpaca_symbol(
    ticker: str, strike: float, expiration: str, opt_type: str
) -> str:
    """OCC-style Alpaca option symbol: TICKER + YYMMDD + C/P + strike*1000.

    Single source of truth for the provider contract key used by the
    option-data endpoints and order routing. ``expiration`` may be
    ``YYYY-MM-DD``/``YYYYMMDD``/a date — normalized to 8 digits here.
    """
    cp = "C" if str(opt_type).lower() in ("c", "call") else "P"
    exp = str(expiration).replace("-", "")[:8]
    return (
        f"{str(ticker).upper()}{exp[2:4]}{exp[4:6]}{exp[6:8]}"
        f"{cp}{round(float(strike) * 1000):08d}"
    )


class AlpacaOptionQuoteSource:
    """Alpaca-backed consolidated quote source for one option leg.

    Wraps an ``OptionHistoricalDataClient`` (the venue-owned data handler
    already builds one via ``build_alpaca_clients``) and resolves a leg's
    two-sided quote via ``get_option_latest_quote`` with a ``get_option_snapshot``
    fallback — the reference live-executor pattern. Non-positive bid/ask (the
    ``-1.0`` no-quote markers on thin contracts) yield an empty frame so the
    fill-time selection treats the leg as missing. ``resolve_rows`` returns a
    single-row ``[bid, ask, mid, timestamp]`` frame with the quote's server
    timestamp (tz-aware UTC).
    """

    def __init__(self, client, *, logger=None) -> None:
        self._client = client
        self._logger = logger or logging.getLogger(
            f"{__name__}.{self.__class__.__name__}"
        )

    def resolve_rows(
        self,
        ticker: str,
        option_kind: str,
        expiry: str,
        strike: float,
        asof: pd.Timestamp | None = None,
    ) -> pd.DataFrame:
        """Resolve one leg's latest consolidated quote to a single usable row."""
        del asof  # a live latest quote is inherently "now"; no window bounds
        symbol = format_alpaca_symbol(ticker, strike, expiry, option_kind)
        # Lazy import so ``import quant.data`` never pulls the Alpaca SDK until a
        # quote is actually requested (same pattern as the data-source registry).
        from alpaca.data.requests import (  # noqa: PLC0415
            OptionLatestQuoteRequest,
            OptionSnapshotRequest,
        )

        quote = None
        try:
            quotes = self._client.get_option_latest_quote(
                OptionLatestQuoteRequest(symbol_or_symbols=symbol)
            )
            quote = quotes.get(symbol) if quotes is not None else None
            if quote is None:
                snaps = self._client.get_option_snapshot(
                    OptionSnapshotRequest(symbol_or_symbols=symbol)
                )
                snap = snaps.get(symbol) if snaps is not None else None
                quote = (
                    getattr(snap, "latest_quote", None) if snap is not None else None
                )
        except Exception as exc:  # pragma: no cover - env-specific network path
            self._logger.warning("Alpaca option quote failed for %s: %s", symbol, exc)
        if quote is None:
            return pd.DataFrame(columns=pd.Index(list(_QUOTE_ROW_COLUMNS)))
        bid = float(getattr(quote, "bid_price", 0.0) or 0.0)
        ask = float(getattr(quote, "ask_price", 0.0) or 0.0)
        if bid <= 0.0 or ask <= 0.0:
            return pd.DataFrame(columns=pd.Index(list(_QUOTE_ROW_COLUMNS)))
        return pd.DataFrame(
            [
                {
                    "bid": bid,
                    "ask": ask,
                    "mid": (bid + ask) / 2.0,
                    "timestamp": getattr(quote, "timestamp", None),
                }
            ],
            columns=pd.Index(list(_QUOTE_ROW_COLUMNS)),
        )


__all__ = [
    "AlpacaOptionQuoteSource",
    "CbboQuoteMissingError",
    "OptionQuoteSource",
    "format_alpaca_symbol",
    "resolve_cbbo_option_snapshot",
]
