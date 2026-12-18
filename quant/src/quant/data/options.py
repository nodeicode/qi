"""The one general quote surface for the data layer.

One module, one front door: the per-leg quote resolver (``resolve_option_quotes``
returning a typed ``Quote`` per instrument), the OCC-style Alpaca option symbol builder
(``format_alpaca_symbol``), and the Alpaca-backed quote source
(``AlpacaQuoteSource``) that resolves a typed instrument's two-sided quote from
the venue-owned option/stock data clients.

Quote *selection* (usable rows only, newest at-or-before the fill instant,
bounded age) is pure pandas over an injectable row frame, so the backtest
path can serve any deterministic quote history and tests run offline with
synthetic rows; the shipped Alpaca source is a thin adapter over the venue's
data clients.

The quote surface is asset-class-agnostic: ``QuoteSource.resolve`` keys on a
typed ``Instrument`` and branches on the asset class inside the source.  A fill
prices from the real quote row for exactly the instrument being filled — the
facts that distinguish an option leg (kind, strike, expiry) live on the
``OptionInstrument``, never in the quote rows.

There is deliberately no synthetic / model-price path: every fill — entry and
exit alike — must price from a real quote row, and a leg the surface cannot
price aborts the fill (``CbboQuoteMissingError``), exactly like the reference
executor's missing-leg abort. Nothing here imports the terminal
``quant.backtest`` / ``quant.strategies`` packages.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

import numpy as np
import pandas as pd

from quant.data.cache import ArrowIpcCache, CacheKey, SimpleDatasetSpec
from quant.data.cache.paths import resolve_option_cache_root
from quant.instruments import Instrument, OptionInstrument

logger = logging.getLogger(__name__)
logging.getLogger(__name__).addHandler(logging.NullHandler())

# Canonical per-instrument quote-row shape a source returns: two-sided premiums
# plus the quote's timestamp (tz-aware UTC). ``resolve_cbbo_option_snapshot``
# selects against this exact surface; an empty frame means the instrument has
# no usable quote.
_QUOTE_ROW_COLUMNS: tuple[str, ...] = ("bid", "ask", "mid", "timestamp")


# Shared empty result for a contract with no usable rows. Quote resolution runs
# once per leg per fill, so constructing a fresh empty DataFrame on every miss
# is real time on a long backtest; the frame is returned as a read-only value and
# no caller may mutate it (callers only test ``.empty`` or select from it).
_EMPTY_QUOTE_FRAME = pd.DataFrame(columns=pd.Index(list(_QUOTE_ROW_COLUMNS)))


def _empty_quote_frame() -> pd.DataFrame:
    """The shared empty frame carrying the canonical quote-row columns."""
    return _EMPTY_QUOTE_FRAME


def _utc_ns(value) -> int:
    """One instant as int64 UTC nanoseconds (a naive stamp means naive-UTC)."""
    ts = pd.Timestamp(value)
    utc = ts.tz_convert("UTC") if ts.tzinfo is not None else ts.tz_localize("UTC")
    return int(utc.value)


def _quote_stamp_ns(frame: pd.DataFrame) -> np.ndarray:
    """A quote frame's stamp column as sorted int64 UTC-ns.

    Building this once per contract lets every fill-time lookup be a binary
    search instead of a datetime comparison over the whole row frame. A frame
    with no rows yields an empty array, so callers never branch on ``None`` for
    a contract the cache simply does not hold.
    """
    if frame is None or frame.empty or "timestamp" not in frame.columns:
        return np.zeros(0, dtype=np.int64)
    stamps = frame["timestamp"]
    dtype = stamps.dtype
    if isinstance(dtype, pd.DatetimeTZDtype):
        # An already-UTC column converts through a plain dtype view; anything
        # else needs pandas' timezone conversion, which materializes a new array.
        if str(dtype.tz) != "UTC":
            stamps = stamps.dt.tz_convert("UTC")
    elif not pd.api.types.is_datetime64_dtype(dtype):
        stamps = pd.to_datetime(stamps, utc=True)
    return np.ascontiguousarray(stamps.to_numpy(dtype="datetime64[ns]").view("int64"))


@dataclass(frozen=True)
class Quote:
    """One instrument's two-sided consolidated quote ($/share).

    ``ts_used`` is the timestamp of the quote row that priced the instrument
    (naive-UTC ISO string) and ``source`` the surface label, so a fill record can
    state exactly which row priced it. Option facts (kind, strike, expiry) stay
    on the ``OptionInstrument`` — a quote carries prices only.
    """

    bid: float
    ask: float
    mid: float
    ts_used: str | None = None
    source: str = "alpaca"


class CbboQuoteMissingError(ValueError):
    """A required consolidated best bid/offer quote row is missing for a leg.

    Raised by :func:`resolve_cbbo_option_snapshot` when no quote source is
    configured or a leg has no usable at-or-before row — the missing-leg
    abort. A fill the surface cannot price cannot materialize, so there is no
    fallback quote of any kind.
    """


class QuoteSource(Protocol):
    """A uniform quote provider keyed on typed ``Instrument`` objects.

    Resolves any instrument to a ``[bid, ask, mid, timestamp]`` frame (tz-aware
    UTC timestamps); an empty frame means that instrument has no usable quote.
    The seam is asset-class-agnostic: an option leg and its underlying equity
    resolve through the same call, and the option facts themselves live on the
    ``OptionInstrument`` (kind, strike, expiry), never in the quote rows.
    Deterministic sources (pre-fetched history, test fixtures) serve the
    backtest path; the shipped :class:`AlpacaQuoteSource` serves the live
    venue path.
    """

    def resolve(self, instrument: Instrument, asof: pd.Timestamp) -> pd.DataFrame:
        """Return usable quote rows for *instrument* at/around *asof* (possibly empty)."""
        ...


def _leg_label(leg: OptionInstrument) -> tuple[str, float | None]:
    """(kind, strike) identity of a leg for a missing-quote message."""
    kind = leg.option_kind
    return (kind.value if kind is not None else "", leg.strike)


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
) -> Quote | None:
    """Pick the fill-time quote row for one instrument (at-or-before selection).

    Rows with non-positive bid or ask (the provider's ``-1.0`` "no quote"
    markers on thin contracts) can never price a fill and are skipped.
    At-or-before selection is execution semantics — a live fill cannot consume
    a quote that has not occurred yet, and future quotes are never read.
    ``max_age_seconds`` bounds how old a row may be at the fill instant (rows
    older than the cap are treated as unusable, exactly like a cache miss).
    Returns the quote plus ``ts_used`` (the row's naive-UTC timestamp) or
    ``None`` when no usable row exists.
    """
    if frame is None or frame.empty:
        return None
    if not set(_QUOTE_ROW_COLUMNS).issubset(frame.columns):
        return None
    fill_ns = pd.Timestamp(fill_time_utc).value
    bid = frame["bid"].to_numpy(dtype=float)
    ask = frame["ask"].to_numpy(dtype=float)
    mid = frame["mid"].to_numpy(dtype=float)
    # Rows with non-positive bid or ask can never price a fill.
    usable = (bid > 0.0) & (ask > 0.0)
    if not usable.any():
        return None
    # The timestamp column as int nanoseconds: a tz-aware column is normalized to
    # UTC, a naive column is already the naive-UTC convention. A column that is
    # already UTC converts through a plain dtype view (a few microseconds);
    # anything else needs pandas' timezone conversion, which costs an order of
    # magnitude more because it materializes a new array. This selector runs on
    # every fill-time quote lookup, so that difference dominates a long backtest.
    ts_col = frame["timestamp"]
    if isinstance(ts_col.dtype, pd.DatetimeTZDtype):
        ts_ns = (
            ts_col.to_numpy(dtype="datetime64[ns]")
            if str(ts_col.dtype.tz) == "UTC"
            else ts_col.dt.tz_convert("UTC")
            .to_numpy(dtype="datetime64[ns]")
            .view("int64")
        )
    else:
        ts_ns = pd.to_datetime(ts_col).to_numpy(dtype="datetime64[ns]")
    ts_ns = np.ascontiguousarray(ts_ns).view("int64")
    if ts_ns.size > 1 and np.any(ts_ns[1:] < ts_ns[:-1]):
        # Out-of-order rows (a source that did not sort): rank by time, then
        # select among the usable rows only.
        usable_pos = np.flatnonzero(usable)
        order = ts_ns[usable_pos].argsort(kind="stable")
        usable_pos = usable_pos[order]
        ts_ns = ts_ns[usable_pos]
        pos = int(ts_ns.searchsorted(fill_ns, side="right")) - 1
        if pos < 0:
            return None
        idx = int(usable_pos[pos])
    else:
        # Ascending stamps (the normal case, and the shape every historical
        # source returns): binary-search the at-or-before position, then walk
        # back over any unpriced rows. A reversal scan is cheaper than building
        # and sorting a usable-only subset.
        pos = int(ts_ns.searchsorted(fill_ns, side="right")) - 1
        while pos >= 0 and not bool(usable[pos]):
            pos -= 1
        if pos < 0:
            return None
        idx = pos
    if max_age_seconds is not None:
        age = float((fill_ns - int(ts_ns[pos])) / 1_000_000_000)
        if age > float(max_age_seconds):
            return None
    return Quote(
        bid=float(bid[idx]),
        ask=float(ask[idx]),
        mid=float(mid[idx]),
        ts_used=pd.Timestamp(ts_ns[pos], unit="ns").isoformat(),
    )


def resolve_option_quotes(
    legs: Iterable[OptionInstrument],
    asof: pd.Timestamp,
    *,
    quote_source: QuoteSource | None = None,
    max_age_seconds: float | None = None,
    source: str = "alpaca",
) -> dict[OptionInstrument, Quote]:
    """Resolve one usable quote per typed leg — every leg must price.

    For each leg the ``quote_source`` resolves its quote rows and the newest
    usable row at-or-before *asof* is selected (optionally bounded by
    ``max_age_seconds``; a stale row counts as a miss). Future quotes are never
    read. The result is keyed by the leg itself, so callers index by the
    instrument they are pricing and never re-derive kind/strike from rows.

    Raises :class:`CbboQuoteMissingError` when no source is configured or any
    leg has no usable row: a fill with an unpriced leg cannot materialize, and
    there is no fallback quote of any kind.
    """
    fill_utc = _ensure_utc(asof)
    ordered = list(legs)
    quotes: dict[OptionInstrument, Quote] = {}
    if quote_source is not None:
        for leg in ordered:
            rows = quote_source.resolve(leg, fill_utc)
            quote = _nearest_quote_at_or_before(
                rows, fill_utc, max_age_seconds=max_age_seconds
            )
            if quote is not None:
                quotes[leg] = replace(quote, source=source)
    missing = [leg for leg in ordered if leg not in quotes]
    if missing:
        raise CbboQuoteMissingError(
            f"legs without a usable quote at/before {asof}: "
            f"{[_leg_label(leg) for leg in missing]}"
        )
    return quotes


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


class AlpacaQuoteSource:
    """Alpaca-backed consolidated quote source for a typed instrument.

    Wraps the venue-owned option/stock data clients and resolves an
    instrument's two-sided quote from the matching asset-class branch: an
    option leg via ``get_option_latest_quote`` with a ``get_option_snapshot``
    fallback (the OCC-style contract key built off the instrument's facts), an
    equity via the stock latest-quote endpoint on its plain symbol — the
    reference live-executor pattern. Non-positive bid/ask (the ``-1.0``
    no-quote markers on thin contracts) yield an empty frame so the fill-time
    selection treats the instrument as missing. ``resolve`` returns a
    single-row ``[bid, ask, mid, timestamp]`` frame with the quote's server
    timestamp (tz-aware UTC).  The option client is required; the stock client
    is optional, so a data-only venue stays usable without one.
    """

    def __init__(
        self,
        option_client,
        *,
        stock_client=None,
        logger=None,
    ) -> None:
        self._option_client = option_client
        self._stock_client = stock_client
        self._logger = logger or logging.getLogger(
            f"{__name__}.{self.__class__.__name__}"
        )

    def resolve(
        self, instrument: Instrument, asof: pd.Timestamp | None = None
    ) -> pd.DataFrame:
        """Resolve one instrument's latest consolidated quote to a usable row."""
        del asof  # a live latest quote is inherently "now"; no window bounds
        if isinstance(instrument, OptionInstrument):
            return self._resolve_option(instrument)
        return self._resolve_equity(instrument)

    def _resolve_option(self, instrument: OptionInstrument) -> pd.DataFrame:
        """One usable row for an option leg from its OCC contract key."""
        underlying = getattr(instrument, "underlying", None)
        ticker = str(getattr(underlying, "symbol", instrument.symbol))
        symbol = format_alpaca_symbol(
            ticker,
            float(instrument.strike or 0.0),
            str(instrument.expiration or ""),
            str(instrument.option_kind or ""),
        )
        # Lazy import so ``import quant.data`` never pulls the Alpaca SDK until a
        # quote is actually requested (same pattern as the data-source registry).
        from alpaca.data.requests import (  # noqa: PLC0415
            OptionLatestQuoteRequest,
            OptionSnapshotRequest,
        )

        quote = None
        try:
            quotes = self._option_client.get_option_latest_quote(
                OptionLatestQuoteRequest(symbol_or_symbols=symbol)
            )
            quote = quotes.get(symbol) if quotes is not None else None
            if quote is None:
                snaps = self._option_client.get_option_snapshot(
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

    def _resolve_equity(self, instrument: Instrument) -> pd.DataFrame:
        """One usable row for an equity from the stock latest-quote endpoint."""
        if self._stock_client is None:
            return pd.DataFrame(columns=pd.Index(list(_QUOTE_ROW_COLUMNS)))
        # Lazy import (same pattern as the option branch above).
        from alpaca.data.requests import (  # noqa: PLC0415
            StockLatestQuoteRequest,
        )

        symbol = instrument.symbol
        quote = None
        try:
            quotes = self._stock_client.get_latest_quote(
                StockLatestQuoteRequest(symbol_or_symbols=symbol)
            )
            quote = quotes.get(symbol) if quotes is not None else None
        except Exception as exc:  # pragma: no cover - env-specific network path
            self._logger.warning("Alpaca stock quote failed for %s: %s", symbol, exc)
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


#: Cached option-bar intervals, finest first. A leg's quotes are read from the
#: finest interval that holds it, so a research window that mixes a second-precision
#: era with a minute-precision one still resolves one consistent surface.
OPTION_BAR_INTERVALS: tuple[str, ...] = ("cbbo-1s", "cbbo-1m")

#: Cache identity of the historical per-contract quote series: one provider
#: dataset (``option_bars``) keyed per contract, one row per quote update.
_OPTION_SERIES_SPEC = SimpleDatasetSpec(
    name="option_bars",
    timestamp_column="timestamp",
    identity_columns=("timestamp",),
    required_columns=("timestamp", "bid", "ask"),
)


def _option_instrument_key(instrument: OptionInstrument) -> tuple[str, str, str, float]:
    """``(ticker, option_type, expiration, strike)`` facts of one cached contract."""
    underlying = getattr(instrument, "underlying", None)
    ticker = str(getattr(underlying, "symbol", instrument.symbol))
    kind = str(instrument.option_kind or "").lower()
    return (
        ticker.upper(),
        "CALL" if kind in ("c", "call") else "PUT",
        str(instrument.expiration or ""),
        float(instrument.strike or 0.0),
    )


class OptionBarQuoteSource:
    """Historical consolidated option quotes from the on-disk option-bar cache.

        The backtest counterpart of :class:`AlpacaQuoteSource`: instead of asking a
        live endpoint for the newest quote, this serves the real per-contract
        consolidated quote history the machine already holds (the ``option_bars``
        cache written by the market-data path), so a backtest prices every leg from
    the same real two-sided quote stream a live fill would consume.

        Resolution is strictly causal: ``resolve`` returns only rows stamped at or
        before the requested instant (a fill can never consume a later quote), and
        the newest usable at-or-before row is what the shared resolver selects. The
        cache is looked up per typed option contract through its own facts (ticker,
        kind, expiration, strike) — never through a price or a strike guess — and a
        contract the cache does not hold resolves to an empty frame, which the
        resolver reports as the usual missing-leg abort (no synthesized price).

        ``intervals`` lists the cached cadences to try, finest first. A missing
        cache directory is a supported state: every lookup then resolves empty, so
        a machine without the history fails loudly on fills instead of silently
        pricing from nothing.
    """

    def __init__(
        self,
        cache_dir: str | Path | None = None,
        *,
        intervals: tuple[str, ...] = OPTION_BAR_INTERVALS,
        max_age_seconds: float | None = None,
    ) -> None:
        self._cache_dir = (
            Path(cache_dir).expanduser()
            if cache_dir is not None
            else resolve_option_cache_root()
        )
        self._intervals = tuple(intervals)
        self._max_age_seconds = max_age_seconds
        self._cache: ArrowIpcCache | None = None
        # One read per contract: a 0-DTE leg's whole quote life is a single
        # session, so caching by contract identity keeps a full research run to
        # one cache read per leg instead of one per fill-time lookup.
        self._frames: dict[tuple[str, str, str, float, str], pd.DataFrame] = {}
        # Each memoized frame's stamp column as sorted int64 UTC-ns, built once
        # with the read: the at-or-before selection then costs one binary search
        # per lookup instead of a datetime comparison over the row frame.
        self._frame_ns: dict[tuple[str, str, str, float, str], np.ndarray] = {}
        # Last looked-up contract, so a repeated lookup (a leg priced at entry
        # and again at exit) skips rebuilding its cache key.
        self._last_lookup: (
            tuple[tuple[str, str, str, float], pd.DataFrame, np.ndarray] | None
        ) = None

    @property
    def cache_dir(self) -> Path:
        """The option cache directory this source reads (``…/options``)."""
        return self._cache_dir

    def available(self) -> bool:
        """True when a readable option cache catalog exists on this machine."""
        return (self._cache_dir / "arrow_ipc_v1" / "catalog.sqlite").is_file()

    def resolve(
        self, instrument: Instrument, asof: pd.Timestamp | None = None
    ) -> pd.DataFrame:
        """Cached quote rows for one contract at or before *asof*.

        The underlying equity resolves empty: bars are the backtest's spot
        source (the served spot comes from the closed bar grid), so this source
        carries option legs only rather than pretending to quote an equity.
        """
        if not isinstance(instrument, OptionInstrument) or asof is None:
            return _empty_quote_frame()
        frame, ts_ns = self._contract_series(instrument)
        if frame.empty or ts_ns.size == 0:
            return _empty_quote_frame()
        cutoff_ns = _utc_ns(asof)
        # ``side="right"`` returns the count of rows stamped at or before the
        # cutoff, so the slice keeps exactly the at-or-before rows the previous
        # datetime comparison selected — in row order, with no full-frame mask
        # and no copy of the whole series per lookup.
        hi = int(np.searchsorted(ts_ns, cutoff_ns, side="right"))
        if hi <= 0:
            return _empty_quote_frame()
        if self._max_age_seconds is not None:
            age = (cutoff_ns - int(ts_ns[hi - 1])) / 1_000_000_000
            if age > float(self._max_age_seconds):
                return _empty_quote_frame()
        return frame.iloc[:hi]

    def frame_between(self, instrument: Instrument, start, end) -> pd.DataFrame:
        """Rows stamped in ``[start, end]`` for one contract (both bounds closed).

        The windowed form of :meth:`resolve`: it slices the memoized series with
        the same int64 stamp array, so serving a range costs a binary search on a
        series the source already holds rather than a fresh cache read. An
        instrument the cache cannot price yields the empty canonical frame.
        """
        if not isinstance(instrument, OptionInstrument):
            return _empty_quote_frame()
        frame, ts_ns = self._contract_series(instrument)
        if frame.empty or ts_ns.size == 0:
            return _empty_quote_frame()
        lo = int(np.searchsorted(ts_ns, _utc_ns(start), side="left"))
        hi = int(np.searchsorted(ts_ns, _utc_ns(end), side="right"))
        if hi <= lo:
            return _empty_quote_frame()
        return frame.iloc[lo:hi]

    def _contract_series(
        self, instrument: OptionInstrument
    ) -> tuple[pd.DataFrame, np.ndarray]:
        """The cached quote series for one contract plus its int64 UTC-ns stamps.

        The read happens once per contract and both halves are memoized
        together, so the caller gets the frame and the sorted stamp array that
        indexes it without re-deriving either.
        """
        key_facts = _option_instrument_key(instrument)
        last = self._last_lookup
        if last is not None and last[0] == key_facts:
            return last[1], last[2]
        ticker, opt_type, expiration, strike = key_facts
        frame = _empty_quote_frame()
        ts_ns: np.ndarray = np.zeros(0, dtype=np.int64)
        for interval in self._intervals:
            memo_key = (*key_facts, interval)
            cached = self._frames.get(memo_key)
            if cached is None:
                cached = self._read_series(
                    ticker, opt_type, expiration, strike, interval
                )
                self._frames[memo_key] = cached
                self._frame_ns[memo_key] = _quote_stamp_ns(cached)
            if not cached.empty:
                frame = cached
                ts_ns = self._frame_ns[memo_key]
                break
        self._last_lookup = (key_facts, frame, ts_ns)
        return frame, ts_ns

    def _contract_frame(self, instrument: OptionInstrument) -> pd.DataFrame:
        """The cached quote series for one contract (read once, then memoized)."""
        return self._contract_series(instrument)[0]

    @staticmethod
    def _cache_key(key_facts: tuple[str, str, str, float], interval: str) -> CacheKey:
        """The catalog identity of one contract's series at one interval."""
        ticker, opt_type, expiration, strike = key_facts
        return CacheKey.build(
            dataset="option_bars",
            provider="market",
            asset_class="option",
            instrument={
                "ticker": ticker,
                "expiration": expiration,
                "option_type": opt_type,
                "strike": strike,
            },
            interval=interval,
        )

    def _read_series(
        self,
        ticker: str,
        opt_type: str,
        expiration: str,
        strike: float,
        interval: str,
    ) -> pd.DataFrame:
        """Read one contract's full cached quote history (empty when absent)."""
        if not self.available():
            return _empty_quote_frame()
        return self._read_key(
            self._cache_key((ticker, opt_type, expiration, strike), interval)
        )

    def _read_key(self, key: CacheKey) -> pd.DataFrame:
        """Read one cached contract series by its catalog identity."""
        read = self._cache_instance().read_range(
            key,
            _OPTION_SERIES_SPEC,
            pd.Timestamp("1970-01-01", tz="UTC"),
            pd.Timestamp("2100-01-01", tz="UTC"),
            columns=list(_QUOTE_ROW_COLUMNS),
        )
        if read is None or read.table.num_rows == 0:
            return _empty_quote_frame()
        # ``read_range`` hands back the decoded Arrow table with the column
        # projection and window already applied, and carrying tz-aware UTC
        # stamps. ``to_pandas`` shares those buffers (no nulls, matching dtypes),
        # so this is the zero-copy handoff rather than a re-encode: the table it
        # fully normalized here before was rebuilt at a per-row pandas price.
        # A series missing a required quote column resolves to an unusable frame,
        # which the resolver reports as the usual missing-leg abort.
        return read.table.to_pandas()

    def _cache_instance(self) -> ArrowIpcCache:
        """The lazily-constructed cache handle (one per source instance)."""
        if self._cache is None:
            self._cache = ArrowIpcCache(self._cache_dir)
        return self._cache


class OptionBarQuoteHandler:
    """``DataSourceProtocol`` fulfilment of a typed option-quote subscription.

    Serves the same on-disk consolidated quote history as
    :class:`OptionBarQuoteSource`, but through the data seam the pipeline
    already reads (``get_data(subscription, start, end)``), so an option quote
    subscription is fulfilled by the venue's data registry exactly like a bars
    subscription and the engine needs no datatype-specific code path. The
    contract's facts come from the subscription's typed ``OptionInstrument``
    (kind, strike, expiration) — never from a price or a strike guess.

    Reads are instant after the first lookup for a contract because the series
    is memoized at the per-contract granularity the cache stores, and the window
    is a binary-search slice of it. Returned rows use the canonical quote shape
    ``[bid, ask, mid, timestamp]`` with tz-aware UTC stamps.
    """

    def __init__(
        self,
        cache_dir: str | Path | None = None,
        *,
        intervals: tuple[str, ...] = OPTION_BAR_INTERVALS,
        max_age_seconds: float | None = None,
    ) -> None:
        self._source = OptionBarQuoteSource(
            cache_dir, intervals=intervals, max_age_seconds=max_age_seconds
        )

    @property
    def source(self) -> OptionBarQuoteSource:
        """The quote source backing this handler (same memo across reads)."""
        return self._source

    def available(self) -> bool:
        """True when a readable option cache catalog exists on this machine."""
        return self._source.available()

    def get_data(
        self,
        subscription,
        start,
        end,
        *,
        use_cache: bool = True,
        adjustment: str | None = None,
    ) -> pd.DataFrame:
        """Fulfill an option-quote subscription for ``[start, end]``."""
        del use_cache, adjustment  # the on-disk series is already the cache
        instrument = getattr(subscription, "instrument", None)
        if not isinstance(instrument, OptionInstrument):
            raise ValueError(
                "OptionBarQuoteHandler serves option-quote subscriptions only; "
                f"got instrument {instrument!r}"
            )
        return self._source.frame_between(instrument, start, end)


__all__ = [
    "OPTION_BAR_INTERVALS",
    "AlpacaQuoteSource",
    "CbboQuoteMissingError",
    "OptionBarQuoteHandler",
    "OptionBarQuoteSource",
    "Quote",
    "QuoteSource",
    "format_alpaca_symbol",
    "resolve_option_quotes",
]
