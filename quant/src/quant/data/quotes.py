"""The generic two-sided quote surface.

A quote is a plain market fact — one instrument, a bid, an ask, a timestamp.
This module owns the two things every quote-driven strategy must agree on:

* the **row shape** a source returns (``bid`` / ``ask`` / ``mid`` /
  ``timestamp``), and
* the **selection rule** used to price a fill: newest row at-or-before the
  fill instant, non-positive rows skipped, optionally age-bounded, with no
  synthetic fallback.

It deliberately knows nothing about options, vendors, or storage.  A source is
any object implementing :class:`QuoteSource`; the shipped
``quant.data.providers.alpaca.AlpacaQuoteSource`` is one implementation, and a
backtest can supply an on-disk history reader, a fixture, or a test double.
The option facts that distinguish a contract (kind, strike, expiry) live on the
typed :class:`~quant.instruments.option.OptionInstrument`; a quote row carries
prices only.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

import numpy as np
import pandas as pd

from quant.instruments import Instrument

#: Canonical per-instrument quote-row shape.  A source may return a tz-aware or
#: naive timestamp column; selection normalizes it to UTC nanoseconds.
QUOTE_COLUMNS: tuple[str, ...] = ("bid", "ask", "mid", "timestamp")


#: Shared empty result for an instrument with no usable rows.  Selection runs
#: once per leg per fill, so a fresh empty frame per miss is real cost on a long
#: backtest; callers must treat this as read-only.
_EMPTY_QUOTE_FRAME = pd.DataFrame(columns=pd.Index(list(QUOTE_COLUMNS)))


def empty_quote_frame() -> pd.DataFrame:
    """The shared empty frame carrying the canonical quote columns."""
    return _EMPTY_QUOTE_FRAME


def _utc_ns(value) -> int:
    """One instant as int64 UTC nanoseconds (a naive stamp means naive-UTC)."""
    ts = pd.Timestamp(value)
    utc = ts.tz_convert("UTC") if ts.tzinfo is not None else ts.tz_localize("UTC")
    return int(utc.value)


def _stamp_ns(frame: pd.DataFrame) -> np.ndarray:
    """A quote frame's timestamp column as contiguous int64 UTC-ns."""
    if frame is None or frame.empty or "timestamp" not in frame.columns:
        return np.zeros(0, dtype=np.int64)
    stamps = frame["timestamp"]
    dtype = stamps.dtype
    if isinstance(dtype, pd.DatetimeTZDtype):
        if str(dtype.tz) != "UTC":
            stamps = stamps.dt.tz_convert("UTC")
    elif not pd.api.types.is_datetime64_dtype(dtype):
        stamps = pd.to_datetime(stamps, utc=True)
    return np.ascontiguousarray(stamps.to_numpy(dtype="datetime64[ns]").view("int64"))


@dataclass(frozen=True)
class Quote:
    """One instrument's two-sided quote ($/share)."""

    bid: float
    ask: float
    mid: float
    ts_used: str | None = None
    source: str = ""

    @property
    def spread(self) -> float:
        """Ask minus bid (never negative for a usable quote)."""
        return self.ask - self.bid


class QuoteMissingError(ValueError):
    """A required quote row is missing for an instrument.

    Raised by :func:`resolve_quotes` when no source is configured or an
    instrument has no usable at-or-before row.  A fill the surface cannot price
    does not materialize; there is deliberately no model-price fallback.
    """


#: Backwards-compatible name used by earlier option-seam consumers.
CbboQuoteMissingError = QuoteMissingError


class QuoteSource(Protocol):
    """A uniform quote provider keyed on typed ``Instrument`` objects.

    ``resolve`` returns usable rows at or around *asof* (possibly empty) in the
    canonical :data:`QUOTE_COLUMNS` shape.  The seam is asset-class-agnostic:
    an option leg and its underlying resolve through the same call.
    """

    def resolve(self, instrument: Instrument, asof: pd.Timestamp) -> pd.DataFrame:
        """Return quote rows for *instrument* at/around *asof* (possibly empty)."""
        ...


def _ensure_utc(value) -> pd.Timestamp:
    """Normalize a fill bound to tz-aware UTC (naive means naive-UTC)."""
    ts = pd.Timestamp(value)
    if ts.tzinfo is None:
        return ts.tz_localize("UTC")
    return ts.tz_convert("UTC")


def newest_quote(
    frame: pd.DataFrame,
    asof: pd.Timestamp,
    *,
    max_age_seconds: float | None = None,
    source: str = "",
) -> Quote | None:
    """Select the newest usable row at-or-before *asof*.

    Rows with a non-positive bid or ask (provider "no quote" markers on thin
    contracts) can never price a fill and are skipped.  Future rows are never
    read: a live fill cannot consume a quote that has not happened, and a
    backtest must not look ahead.  ``max_age_seconds`` treats a row older than
    the bound as a miss.  Returns ``None`` when no usable row exists.
    """
    if frame is None or frame.empty:
        return None
    if not set(QUOTE_COLUMNS).issubset(frame.columns):
        return None
    fill_ns = pd.Timestamp(asof).value
    bid = frame["bid"].to_numpy(dtype=float)
    ask = frame["ask"].to_numpy(dtype=float)
    mid = frame["mid"].to_numpy(dtype=float)
    usable = (bid > 0.0) & (ask > 0.0)
    if not usable.any():
        return None
    ts_ns = _stamp_ns(frame)
    if ts_ns.size == 0:
        return None
    if ts_ns.size > 1 and np.any(ts_ns[1:] < ts_ns[:-1]):
        # Out-of-order rows: rank the usable rows by time before selecting.
        usable_pos = np.flatnonzero(usable)
        usable_pos = usable_pos[ts_ns[usable_pos].argsort(kind="stable")]
        ordered_ns = ts_ns[usable_pos]
        pos = int(ordered_ns.searchsorted(fill_ns, side="right")) - 1
        if pos < 0:
            return None
        idx = int(usable_pos[pos])
        used_ns = int(ordered_ns[pos])
    else:
        pos = int(ts_ns.searchsorted(fill_ns, side="right")) - 1
        while pos >= 0 and not bool(usable[pos]):
            pos -= 1
        if pos < 0:
            return None
        idx = pos
        used_ns = int(ts_ns[pos])
    if max_age_seconds is not None:
        age = (fill_ns - used_ns) / 1_000_000_000
        if age > float(max_age_seconds):
            return None
    return Quote(
        bid=float(bid[idx]),
        ask=float(ask[idx]),
        mid=float(mid[idx]),
        ts_used=pd.Timestamp(used_ns, unit="ns").isoformat(),
        source=source,
    )


def resolve_quotes(
    instruments: Iterable[Instrument],
    asof: pd.Timestamp,
    *,
    quote_source: QuoteSource | None = None,
    max_age_seconds: float | None = None,
    source: str = "",
) -> dict[Instrument, Quote]:
    """Resolve one usable quote per instrument — every instrument must price.

    The all-or-nothing contract belongs to the execution seam: a fill with an
    unpriced leg cannot materialize, so a miss aborts the whole call rather than
    pricing a subset.  The result is keyed by the instrument itself.
    """
    fill_utc = _ensure_utc(asof)
    ordered = list(instruments)
    quotes: dict[Instrument, Quote] = {}
    if quote_source is not None:
        for instrument in ordered:
            quote = newest_quote(
                quote_source.resolve(instrument, fill_utc),
                fill_utc,
                max_age_seconds=max_age_seconds,
                source=source or type(quote_source).__name__,
            )
            if quote is not None:
                quotes[instrument] = quote
    missing = [instrument for instrument in ordered if instrument not in quotes]
    if missing:
        labels = [
            (getattr(i, "symbol", ""), getattr(i, "strike", None)) for i in missing
        ]
        raise QuoteMissingError(f"no usable quote at/before {asof} for: {labels}")
    return quotes


#: Backwards-compatible name for the per-leg resolver.
resolve_option_quotes = resolve_quotes


__all__ = [
    "QUOTE_COLUMNS",
    "CbboQuoteMissingError",
    "Quote",
    "QuoteMissingError",
    "QuoteSource",
    "empty_quote_frame",
    "newest_quote",
    "resolve_option_quotes",
    "resolve_quotes",
]
