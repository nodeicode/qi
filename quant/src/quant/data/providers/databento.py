"""Databento market-data adapter: bars, quotes, chains, books, and spreads.

Databento is the provider that can see the whole derivatives surface: CME
Globex futures and futures spreads, options on futures, OPRA equity options,
and full market-by-price depth. A request is routed to a dataset from the
instrument's asset class and venue, and to the right symbology for the
instrument's shape:

* plain equities/futures/options use ``raw_symbol``;
* continuous futures (``ES.c.0``) use ``continuous``;
* an option chain uses the parent symbol ``ROOT.OPT``.

Dataset and schema choices are constructor arguments, so an extension can
target a different exchange feed without editing the adapter. Greek fields do
not exist in Databento's historical schemas; those chain columns stay NaN and
a strategy that needs greeks can compute them from the quote and its own
model.
"""

from __future__ import annotations

import re
from typing import Any

import pandas as pd

from quant.data._times import parse_naive_utc
from quant.data.market_data import (
    DataCapabilityError,
    MarketDataCapabilities,
    OptionChainQuery,
    normalize_option_chain_frame,
    normalize_order_book_frame,
    normalize_quote_frame,
)
from quant.data.subscription import Datatype
from quant.instruments import AssetClass, Instrument, InstrumentClass

_CONTINUOUS_RE = re.compile(r"\.(?:c|n|v)\.\d+$", re.IGNORECASE)

# Venue names Qi instruments commonly carry -> Databento dataset. Unknown
# venues fall through to the constructor's default for their asset class.
_VENUE_DATASETS: dict[str, str] = {
    "CME": "GLBX.MDP3",
    "CME GLOBEX": "GLBX.MDP3",
    "CBOT": "GLBX.MDP3",
    "NYMEX": "GLBX.MDP3",
    "COMEX": "GLBX.MDP3",
    "GLBX": "GLBX.MDP3",
    "NASDAQ": "XNAS.ITCH",
    "XNAS": "XNAS.ITCH",
    "NYSE": "XNYS.PILLAR",
    "XNYS": "XNYS.PILLAR",
    "ARCA": "ARCX.PILLAR",
    "ARCX": "ARCX.PILLAR",
    "OPRA": "OPRA.PILLAR",
}


def _is_future_option(instrument: Instrument) -> bool:
    underlying = instrument.underlying
    return underlying is not None and underlying.asset_class is AssetClass.FUTURE


def _price_column(frame: pd.DataFrame, column: str) -> pd.Series | None:
    if column not in frame.columns:
        return None
    series = frame[column]
    if pd.api.types.is_integer_dtype(series):
        return series.astype("float64") / 1e9
    return pd.to_numeric(series, errors="coerce").astype("float64")


def _size_column(frame: pd.DataFrame, column: str) -> pd.Series | None:
    if column not in frame.columns:
        return None
    return pd.to_numeric(frame[column], errors="coerce").astype("float64")


def _first_price(frame: pd.DataFrame, *columns: str) -> pd.Series | None:
    for column in columns:
        price = _price_column(frame, column)
        if price is not None:
            return price
    return None


def _first_size(frame: pd.DataFrame, *columns: str) -> pd.Series | None:
    for column in columns:
        size = _size_column(frame, column)
        if size is not None:
            return size
    return None


def _event_index(frame: pd.DataFrame, label: str) -> pd.DataFrame:
    """Index a Databento frame by ``ts_event`` as naive-UTC microseconds."""
    out = frame.copy()
    if "ts_event" in out.columns:
        stamps = pd.to_datetime(out["ts_event"], utc=True, errors="coerce")
        out.index = pd.DatetimeIndex(stamps).tz_localize(None).as_unit("us")
    elif isinstance(out.index, pd.DatetimeIndex):
        index = pd.DatetimeIndex(out.index)
        if index.tz is not None:
            index = index.tz_convert("UTC").tz_localize(None)
        out.index = index.as_unit("us")
    else:
        raise DataCapabilityError(
            f"Databento {label} response has no event timestamp column"
        )
    out.index.name = None
    return out.sort_index(kind="stable")


def _option_type(value: Any) -> str | None:
    text = str(value).upper()
    if text in {"C", "CALL"}:
        return "call"
    if text in {"P", "PUT"}:
        return "put"
    return None


class DatabentoMarketDataProvider:
    """Databento-backed quotes, option chains, and order books."""

    name = "databento"

    def __init__(
        self,
        client: Any,
        *,
        default_equity_dataset: str = "XNAS.ITCH",
        default_futures_dataset: str = "GLBX.MDP3",
        default_options_dataset: str = "OPRA.PILLAR",
        dataset_by_venue: dict[str, str] | None = None,
        quote_schema: str = "bbo-1s",
        book_schema: str = "mbp-10",
        logger: Any = None,
    ) -> None:
        self._client = client
        self._default_equity_dataset = default_equity_dataset
        self._default_futures_dataset = default_futures_dataset
        self._default_options_dataset = default_options_dataset
        self._dataset_by_venue = {**_VENUE_DATASETS, **(dataset_by_venue or {})}
        self._quote_schema = quote_schema
        self._book_schema = book_schema
        self._logger = logger

    def capabilities(self) -> MarketDataCapabilities:
        """Databento publishes every shipped datatype including L2 depth."""
        return MarketDataCapabilities(
            provider=self.name,
            datatypes=frozenset(
                {
                    Datatype.BARS,
                    Datatype.QUOTES,
                    Datatype.SPREADS,
                    Datatype.OPTION_CHAIN,
                    Datatype.ORDER_BOOK,
                }
            ),
            max_order_book_depth=10,
            historical_quotes=True,
            historical_option_quotes=True,
            historical_option_chain=True,
            spread_mode="native",
        )

    # ── routing ──────────────────────────────────────────────────────────────
    def dataset_for(self, instrument: Instrument) -> str:
        """Resolve the Databento dataset for *instrument*."""
        if instrument.asset_class is AssetClass.FUTURE:
            return self._venue_dataset(instrument.venue, self._default_futures_dataset)
        if instrument.asset_class is AssetClass.OPTION:
            if _is_future_option(instrument):
                return self._venue_dataset(
                    instrument.venue, self._default_futures_dataset
                )
            return self._venue_dataset(instrument.venue, self._default_options_dataset)
        return self._venue_dataset(instrument.venue, self._default_equity_dataset)

    def stype_for(self, instrument: Instrument) -> str:
        """Resolve Databento input symbology for *instrument*."""
        if instrument.instrument_class is InstrumentClass.CONTINUOUS_FUTURE:
            return "continuous"
        if _CONTINUOUS_RE.search(instrument.symbol):
            return "continuous"
        return "raw_symbol"

    def _venue_dataset(self, venue: str, default: str) -> str:
        return self._dataset_by_venue.get(str(venue).upper(), default)

    def _fetch(
        self,
        dataset: str,
        symbols: Any,
        start,
        end,
        *,
        schema: str,
        stype_in: str = "raw_symbol",
    ) -> pd.DataFrame:
        """Call Databento once and return the raw DataFrame (event-indexed later)."""
        client = getattr(self._client, "timeseries", self._client)
        # Databento treats an unqualified timestamp as UTC; make that explicit
        # so a naive local timestamp can never shift a replay window.
        start = _as_utc(start)
        end = _as_utc(end)
        try:
            store = client.get_range(
                dataset=dataset,
                symbols=symbols,
                schema=schema,
                start=start,
                end=end,
                stype_in=stype_in,
            )
            return store.to_df()
        except Exception as error:  # vendor/network failures are capability-neutral
            if self._logger is not None:
                self._logger.error(
                    "Databento %s request failed for %s [%s, %s]: %s",
                    schema,
                    symbols,
                    start,
                    end,
                    error,
                )
            raise

    # ── quotes ───────────────────────────────────────────────────────────────
    def quotes(
        self,
        instrument: Instrument,
        start,
        end,
        *,
        feed: str | None = None,
        latest: bool = False,
    ) -> pd.DataFrame:
        """Return top-of-book quote events for *instrument*."""
        del feed  # Databento's feed is the dataset, resolved from the venue
        dataset = self.dataset_for(instrument)
        stype = self.stype_for(instrument)
        start_ts, end_ts = parse_naive_utc(start, end)
        raw = self._fetch(
            dataset,
            instrument.symbol,
            start_ts,
            end_ts,
            schema=self._quote_schema,
            stype_in=stype,
        )
        if raw is None or raw.empty:
            return normalize_quote_frame(pd.DataFrame())
        frame = _event_index(raw, "quote")
        bid = _first_price(frame, "bid_px_00", "bid_px")
        ask = _first_price(frame, "ask_px_00", "ask_px")
        if bid is None or ask is None:
            raise DataCapabilityError(
                f"Databento {self._quote_schema} response has no bid/ask price "
                "columns; choose a quote schema for this dataset"
            )
        bid_size = _first_size(frame, "bid_sz_00", "bid_sz")
        ask_size = _first_size(frame, "ask_sz_00", "ask_sz")
        if bid_size is None:
            bid_size = pd.Series(float("nan"), index=frame.index)
        if ask_size is None:
            ask_size = pd.Series(float("nan"), index=frame.index)
        out = pd.DataFrame(
            {
                "BidPrice": bid,
                "AskPrice": ask,
                "BidSize": bid_size,
                "AskSize": ask_size,
            },
            index=frame.index,
        )
        if latest and not out.empty:
            out = out.tail(1)
        return normalize_quote_frame(out)

    # ── order book ───────────────────────────────────────────────────────────
    def order_book(
        self,
        instrument: Instrument,
        start,
        end,
        *,
        depth: int = 1,
        feed: str | None = None,
    ) -> pd.DataFrame:
        """Return long-format market-by-price rows up to *depth* levels."""
        del feed
        if depth <= 0:
            raise ValueError("order-book depth must be positive")
        if depth > 10:
            raise DataCapabilityError(
                "Databento MBP-10 publishes at most 10 price levels; depth must "
                "be <= 10"
            )
        dataset = self.dataset_for(instrument)
        schema = "mbp-1" if depth == 1 else self._book_schema
        start_ts, end_ts = parse_naive_utc(start, end)
        raw = self._fetch(
            dataset,
            instrument.symbol,
            start_ts,
            end_ts,
            schema=schema,
            stype_in=self.stype_for(instrument),
        )
        if raw is None or raw.empty:
            return normalize_order_book_frame(pd.DataFrame())
        frame = _event_index(raw, "order-book")
        parts: list[pd.DataFrame] = []
        for level in range(depth):
            suffix = f"{level:02d}"
            sides = (
                ("bid", f"bid_px_{suffix}", f"bid_sz_{suffix}", f"bid_ct_{suffix}"),
                ("ask", f"ask_px_{suffix}", f"ask_sz_{suffix}", f"ask_ct_{suffix}"),
            )
            for side, px_col, sz_col, ct_col in sides:
                price = _price_column(frame, px_col)
                if price is None:
                    # MBP-1 has only level 00; deeper levels are absent, which
                    # means the book has no row there rather than a zero price.
                    continue
                size = _size_column(frame, sz_col)
                count = _size_column(frame, ct_col)
                part = pd.DataFrame(
                    {
                        "Side": side,
                        "Level": level,
                        "Price": price,
                        "Size": size if size is not None else float("nan"),
                        "OrderCount": count if count is not None else float("nan"),
                    },
                    index=frame.index,
                )
                parts.append(part)
        if not parts:
            raise DataCapabilityError(
                f"Databento {schema} response has no depth columns"
            )
        out = pd.concat(parts).sort_index(kind="stable")
        out = out[out["Price"].notna() & (out["Size"].fillna(0) > 0)]
        return normalize_order_book_frame(out)

    # ── option chain ─────────────────────────────────────────────────────────
    def option_chain(
        self,
        query: OptionChainQuery,
        *,
        feed: str | None = None,
    ) -> pd.DataFrame:
        """Build a chain cross-section from Databento definitions + quotes."""
        del feed
        dataset = self.dataset_for(query.underlying)
        start_ts, end_ts = _query_window(query)
        definitions = self._fetch(
            dataset,
            query.parent_symbol,
            start_ts,
            end_ts,
            schema="definition",
            stype_in="parent",
        )
        if definitions is None or definitions.empty:
            return normalize_option_chain_frame(pd.DataFrame())
        defs = _event_index(definitions, "definition")

        quote_frame = pd.DataFrame()
        try:
            raw_quotes = self._fetch(
                dataset,
                query.parent_symbol,
                start_ts,
                end_ts,
                schema=self._quote_schema,
                stype_in="parent",
            )
            if raw_quotes is not None and not raw_quotes.empty:
                quote_frame = _latest_quotes_by_instrument(raw_quotes)
        except Exception:  # definitions still describe the chain without quotes
            if self._logger is not None:
                self._logger.warning(
                    "Databento chain quotes unavailable for %s; chain rows will "
                    "carry NaN quotes",
                    query.parent_symbol,
                )

        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        as_of = end_ts
        for _, definition in defs.iterrows():
            option_type = _option_type(definition.get("instrument_class"))
            if option_type is None:
                continue
            symbol = str(definition.get("raw_symbol", ""))
            if not symbol or symbol in seen:
                continue
            seen.add(symbol)
            expiration = _expiration_text(definition.get("expiration"))
            strike = _scalar_price(definition.get("strike_price"))
            if expiration is None or strike is None:
                continue
            if query.expiration_gte and expiration < str(query.expiration_gte)[:10]:
                continue
            if query.expiration_lte and expiration > str(query.expiration_lte)[:10]:
                continue
            if query.strike_gte is not None and strike < query.strike_gte:
                continue
            if query.strike_lte is not None and strike > query.strike_lte:
                continue
            if query.option_kind is not None and query.option_kind.value != option_type:
                continue
            instrument_id = definition.get("instrument_id")
            quote = (
                quote_frame.loc[instrument_id]
                if instrument_id in quote_frame.index
                else None
            )
            rows.append(
                {
                    "Underlying": str(
                        definition.get("underlying") or query.underlying.symbol
                    ),
                    "Symbol": symbol,
                    "Expiration": expiration,
                    "Strike": strike,
                    "OptionType": option_type,
                    "BidPrice": _quote_value(quote, "BidPrice"),
                    "AskPrice": _quote_value(quote, "AskPrice"),
                    "BidSize": _quote_value(quote, "BidSize"),
                    "AskSize": _quote_value(quote, "AskSize"),
                    "LastPrice": float("nan"),
                    "Volume": float("nan"),
                    "OpenInterest": float("nan"),
                    "ImpliedVolatility": float("nan"),
                    "Delta": float("nan"),
                    "Gamma": float("nan"),
                    "Theta": float("nan"),
                    "Vega": float("nan"),
                    "Rho": float("nan"),
                    "Timestamp": quote["Timestamp"] if quote is not None else as_of,
                }
            )
        frame = pd.DataFrame(rows)
        if frame.empty:
            return normalize_option_chain_frame(frame)
        frame = frame.sort_values(["Expiration", "Strike", "OptionType"]).reset_index(
            drop=True
        )
        if query.limit is not None:
            frame = frame.head(query.limit)
        return normalize_option_chain_frame(frame)


def _as_utc(value: Any) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _query_window(query: OptionChainQuery) -> tuple[pd.Timestamp, pd.Timestamp]:
    """Resolve a chain's definition/quote window (default: one day to end)."""
    end = query.end if query.end is not None else pd.Timestamp.now(tz="UTC")
    end_ts, _ = parse_naive_utc(end, end)
    start = query.start if query.start is not None else end_ts - pd.Timedelta(days=1)
    start_ts, _ = parse_naive_utc(start, start)
    if start_ts > end_ts:
        raise ValueError("OptionChainQuery.start must be at or before end")
    return start_ts, end_ts


def _expiration_text(value: Any) -> str | None:
    if value is None or (isinstance(value, float) and pd.isna(value)):
        return None
    try:
        stamp = pd.to_datetime(value, utc=True)
    except (TypeError, ValueError):
        return None
    if pd.isna(stamp):
        return None
    return stamp.strftime("%Y-%m-%d")


def _scalar_price(value: Any) -> float | None:
    if value is None:
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(number):
        return None
    # Fixed-point integers are converted here; float columns pass through.
    return number / 1e9 if number > 1e6 else number


def _latest_quotes_by_instrument(raw: pd.DataFrame) -> pd.DataFrame:
    """Latest canonical quote per instrument, indexed by instrument_id."""
    frame = _event_index(raw, "quote")
    bid = _first_price(frame, "bid_px_00", "bid_px")
    ask = _first_price(frame, "ask_px_00", "ask_px")
    if bid is None or ask is None:
        return pd.DataFrame()
    bid_size = _first_size(frame, "bid_sz_00", "bid_sz")
    ask_size = _first_size(frame, "ask_sz_00", "ask_sz")
    quotes = pd.DataFrame(
        {
            "instrument_id": frame["instrument_id"].to_numpy(),
            "BidPrice": bid.to_numpy(),
            "AskPrice": ask.to_numpy(),
            "BidSize": bid_size.to_numpy() if bid_size is not None else float("nan"),
            "AskSize": ask_size.to_numpy() if ask_size is not None else float("nan"),
            "Timestamp": frame.index.to_numpy(),
        }
    )
    quotes = quotes.dropna(subset=["instrument_id"])
    quotes["instrument_id"] = quotes["instrument_id"].astype("int64")
    return (
        quotes.sort_values("Timestamp")
        .groupby("instrument_id")
        .tail(1)
        .set_index("instrument_id")
    )


def _quote_value(quote: Any, column: str) -> float:
    if quote is None:
        return float("nan")
    return float(quote[column])


__all__ = ["DatabentoMarketDataProvider"]
