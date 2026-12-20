"""Point-in-time quotes: one row shape, one selection rule.

A quote is a plain market fact — one instrument, a bid, an ask, a timestamp.
Two things every quote-driven strategy must agree on therefore live here:

* the **row shape** a source returns (``bid`` / ``ask`` / ``mid`` /
  ``timestamp``), and
* the **selection rule** used to price a fill: the newest row at-or-before the
  fill instant, non-positive rows skipped, optionally age-bounded, with no
  synthetic fallback.

What a source *is* stays open. A provider that has quotes answers
:class:`QuoteSource.resolve` for one instrument; nothing requires it to serve
quotes alone — the same vendor object may also serve bars through the
window-keyed ``get_data`` seam, because a vendor is a provider of whatever
datatypes it actually has (a live broker serving equity bars plus live quotes,
a historical store serving option quotes only, a test double serving fixtures).
A fill needs only this module's row shape and rule, so it never learns which of
those answered.

The option facts that distinguish a contract (kind, strike, expiry) live on the
typed :class:`~quant.instruments.option.OptionInstrument`; a quote row carries
prices only.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Protocol

import pandas as pd

from quant.instruments import Instrument

#: Canonical per-instrument quote-row shape.  A source may return a tz-aware or
#: naive timestamp column; selection normalizes it to UTC.
QUOTE_COLUMNS: tuple[str, ...] = ("bid", "ask", "mid", "timestamp")


def empty_quote_frame() -> pd.DataFrame:
    """An empty frame carrying the canonical quote columns.

    The answer for an instrument with no usable quote. A fresh frame per call
    keeps one caller's mutation from leaking into every later miss.
    """
    return pd.DataFrame(columns=pd.Index(list(QUOTE_COLUMNS)))


def _utc(value) -> pd.Timestamp:
    """One instant as tz-aware UTC (a naive stamp means naive-UTC)."""
    ts = pd.Timestamp(value)
    return ts.tz_localize("UTC") if ts.tzinfo is None else ts.tz_convert("UTC")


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


#: Alias kept for callers written against the option-quote spelling.
CbboQuoteMissingError = QuoteMissingError


class QuoteSource(Protocol):
    """A quote provider keyed on typed ``Instrument`` objects.

    One method, so any provider with quotes can satisfy it with a thin adapter
    over the endpoint it already calls: ``resolve`` returns that instrument's
    quote rows at or around *asof* (possibly empty) in the canonical
    :data:`QUOTE_COLUMNS` shape. The seam is asset-class-agnostic — an option
    leg and its underlying resolve through the same call.
    """

    def resolve(self, instrument: Instrument, asof: pd.Timestamp) -> pd.DataFrame:
        """Return quote rows for *instrument* at/around *asof* (possibly empty)."""
        ...


def newest_quote(
    frame: pd.DataFrame,
    asof: pd.Timestamp,
    *,
    max_age_seconds: float | None = None,
    source: str = "",
) -> Quote | None:
    """Select the newest usable row at-or-before *asof*.

    Rows with a non-positive bid or ask (provider "no quote" markers on thin
    contracts) can never price a fill and are skipped. Future rows are never
    read: a live fill cannot consume a quote that has not happened, and a
    backtest must not look ahead. ``max_age_seconds`` treats a row older than
    the bound as a miss. Returns ``None`` when no usable row exists.
    """
    if frame is None or frame.empty:
        return None
    if not set(QUOTE_COLUMNS).issubset(frame.columns):
        return None
    usable = frame[(frame["bid"] > 0.0) & (frame["ask"] > 0.0)]
    if usable.empty:
        return None
    stamps = pd.DatetimeIndex(pd.to_datetime(usable["timestamp"], utc=True))
    # Rank by time first: a provider's rows are normally ordered, but a merged
    # or replayed frame need not be, and "newest" must mean newest by stamp.
    order = stamps.argsort(kind="stable")
    ordered = stamps.take(order)
    bound = _utc(asof)
    # ns-since-epoch integers: one comparable scale for a tz-aware or naive stamp.
    pos = int(ordered.asi8.searchsorted(bound.value, side="right")) - 1
    if pos < 0:
        return None
    used = ordered[pos]
    if pd.isna(used):
        return None  # a row with an unreadable stamp cannot price a fill
    if max_age_seconds is not None:
        age = (bound - used) / pd.Timedelta(seconds=1)
        if age > float(max_age_seconds):
            return None
    row = usable.iloc[order[pos]]
    return Quote(
        bid=float(row["bid"]),
        ask=float(row["ask"]),
        mid=float(row["mid"]),
        ts_used=used.isoformat(),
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
    pricing a subset. The result is keyed by the instrument itself.
    """
    fill_utc = _utc(asof)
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


#: Alias kept for callers written against the option-quote spelling.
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
