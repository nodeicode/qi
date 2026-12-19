"""Alpaca market-data adapter: quotes, option chains, and top-of-book depth.

Alpaca publishes historical equity bars/quotes, historical option bars, and
current option snapshots/chain rows. It does not publish historical option
quotes, Level-2 equity depth, or futures. Those are declared capability
boundaries, not errors to paper over: the adapter raises
:class:`DataCapabilityError` instead of returning a frame that would look like
a quiet market.

The option-chain cross-section is built from Alpaca's snapshot chain endpoint.
Alpaca does not return a chain's contract metadata as typed columns, so the
OCC symbol is parsed for expiration, strike, and right; greeks and implied
volatility come from the snapshot, while fields Alpaca does not publish (open
interest) stay NaN.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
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
from quant.instruments import AssetClass, Instrument, OptionKind

# OCC option symbol: root + YYMMDD + C/P + strike in thousandths.
_OCC_RE = re.compile(r"^(?P<root>.+?)(?P<date>\d{6})(?P<right>[CP])(?P<strike>\d{8})$")


def _is_future(instrument: Instrument) -> bool:
    return instrument.asset_class is AssetClass.FUTURE


def _is_future_option(instrument: Instrument) -> bool:
    underlying = instrument.underlying
    return underlying is not None and underlying.asset_class is AssetClass.FUTURE


def _feed_value(feed: Any, *, options: bool = False) -> Any:
    """Translate a string feed name into the SDK enum the request expects."""
    if feed is None or not isinstance(feed, str):
        return feed
    name = feed.upper()
    if options:
        from alpaca.data.enums import OptionsFeed  # noqa: PLC0415

        return OptionsFeed(name)
    from alpaca.data.enums import DataFeed  # noqa: PLC0415

    return DataFeed(name)


def _parse_occ(symbol: str) -> tuple[str, str, str, float] | None:
    """Parse an OCC symbol into ``(root, expiration, right, strike)``."""
    match = _OCC_RE.match(symbol.upper())
    if match is None:
        return None
    raw_date = match.group("date")
    expiration = f"20{raw_date[0:2]}-{raw_date[2:4]}-{raw_date[4:6]}"
    right = "call" if match.group("right") == "C" else "put"
    strike = int(match.group("strike")) / 1000.0
    return match.group("root"), expiration, right, strike


class AlpacaMarketDataProvider:
    """Alpaca-backed quotes, option chains, and one-level order books."""

    name = "alpaca"

    def __init__(
        self,
        stock_client: Any,
        option_client: Any,
        *,
        logger: Any = None,
    ) -> None:
        self._stock = stock_client
        self._options = option_client
        self._logger = logger

    def capabilities(self) -> MarketDataCapabilities:
        """Alpaca ships every datatype, but depth is top-of-book only."""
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
            max_order_book_depth=1,
            historical_quotes=True,
            historical_option_quotes=False,
            historical_option_chain=False,
            spread_mode="composed",
        )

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
        """Fulfill a quote request for an equity or option instrument."""
        if _is_future(instrument):
            raise DataCapabilityError(
                "Alpaca does not publish futures quotes; use the Databento provider"
            )
        symbol = instrument.symbol
        if instrument.asset_class is AssetClass.OPTION:
            return self._option_quotes(symbol, latest=latest, feed=feed)
        return self._stock_quotes(symbol, start, end, feed=feed, latest=latest)

    def _stock_quotes(
        self,
        symbol: str,
        start,
        end,
        *,
        feed: str | None,
        latest: bool,
    ) -> pd.DataFrame:
        from alpaca.data.requests import (  # noqa: PLC0415
            StockLatestQuoteRequest,
            StockQuotesRequest,
        )

        feed_value = _feed_value(feed)
        if latest:
            response = self._stock.get_stock_latest_quote(
                StockLatestQuoteRequest(symbol_or_symbols=symbol, feed=feed_value)
            )
            quote = response.get(symbol) if isinstance(response, dict) else response
            quotes: Iterable[Any] = [quote] if quote is not None else []
        else:
            start_ts, end_ts = parse_naive_utc(start, end)
            response = self._stock.get_stock_quotes(
                StockQuotesRequest(
                    symbol_or_symbols=symbol,
                    start=start_ts.tz_localize("UTC"),
                    end=end_ts.tz_localize("UTC"),
                    feed=feed_value,
                )
            )
            quotes = self._symbol_rows(response, symbol)
        return _quotes_frame(quotes)

    def _option_quotes(
        self, symbol: str, *, latest: bool, feed: str | None
    ) -> pd.DataFrame:
        if not latest:
            raise DataCapabilityError(
                "Alpaca publishes option quotes only as the latest snapshot; "
                "pass latest=True or use Databento for historical option quotes"
            )
        from alpaca.data.requests import OptionSnapshotRequest  # noqa: PLC0415

        response = self._options.get_option_snapshot(
            OptionSnapshotRequest(
                symbol_or_symbols=symbol, feed=_feed_value(feed, options=True)
            )
        )
        snapshot = response.get(symbol) if isinstance(response, dict) else response
        if snapshot is None or snapshot.latest_quote is None:
            return _quotes_frame([])
        return _quotes_frame([snapshot.latest_quote])

    # ── option chain ─────────────────────────────────────────────────────────
    def option_chain(
        self,
        query: OptionChainQuery,
        *,
        feed: str | None = None,
    ) -> pd.DataFrame:
        """Return Alpaca's current option-chain snapshot for *query*."""
        if _is_future(query.underlying) or _is_future_option(query.underlying):
            raise DataCapabilityError(
                "Alpaca does not publish futures options; use Databento"
            )
        from alpaca.data.requests import OptionChainRequest  # noqa: PLC0415
        from alpaca.trading.enums import ContractType  # noqa: PLC0415

        contract_type = None
        if query.option_kind is OptionKind.CALL:
            contract_type = ContractType.CALL
        elif query.option_kind is OptionKind.PUT:
            contract_type = ContractType.PUT

        response = self._options.get_option_chain(
            OptionChainRequest(
                underlying_symbol=query.underlying.symbol,
                feed=_feed_value(feed, options=True),
                type=contract_type,
                strike_price_gte=query.strike_gte,
                strike_price_lte=query.strike_lte,
                expiration_date_gte=query.expiration_gte,
                expiration_date_lte=query.expiration_lte,
                root_symbol=query.root,
            )
        )
        snapshots = response.values() if isinstance(response, dict) else response
        as_of = query.end if query.end is not None else pd.Timestamp.now(tz="UTC")
        rows = [
            row
            for snapshot in snapshots
            if (row := _chain_row(snapshot, query, as_of)) is not None
        ]
        frame = pd.DataFrame(rows)
        if frame.empty:
            return normalize_option_chain_frame(frame)
        frame = frame.sort_values(["Expiration", "Strike", "OptionType"]).reset_index(
            drop=True
        )
        if query.limit is not None:
            frame = frame.head(query.limit)
        return normalize_option_chain_frame(frame)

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
        """Return a one-level book built from Alpaca's latest quote."""
        if depth > 1:
            raise DataCapabilityError(
                "Alpaca publishes no Level-2 equity/option book; depth>1 needs "
                "the Databento provider"
            )
        quotes = self.quotes(instrument, start, end, feed=feed, latest=True)
        if quotes.empty:
            return normalize_order_book_frame(pd.DataFrame())
        quote = quotes.iloc[-1]
        stamp = pd.Timestamp(quotes.index[-1])
        rows = [
            {
                "Side": "bid",
                "Level": 0,
                "Price": quote["BidPrice"],
                "Size": quote["BidSize"],
                "OrderCount": float("nan"),
            },
            {
                "Side": "ask",
                "Level": 0,
                "Price": quote["AskPrice"],
                "Size": quote["AskSize"],
                "OrderCount": float("nan"),
            },
        ]
        frame = pd.DataFrame(rows, index=pd.DatetimeIndex([stamp, stamp]))
        return normalize_order_book_frame(frame)

    @staticmethod
    def _symbol_rows(response: Any, symbol: str) -> list[Any]:
        """Extract one symbol's rows from an Alpaca set/dict response."""
        try:
            rows = response[symbol]
        except (KeyError, TypeError):
            rows = []
        return list(rows) if rows else []


def _quotes_frame(quotes: Iterable[Any]) -> pd.DataFrame:
    rows = [
        {
            "timestamp": quote.timestamp,
            "BidPrice": quote.bid_price,
            "AskPrice": quote.ask_price,
            "BidSize": quote.bid_size,
            "AskSize": quote.ask_size,
        }
        for quote in quotes
        if quote is not None
    ]
    if not rows:
        return normalize_quote_frame(pd.DataFrame())
    frame = pd.DataFrame(rows).set_index("timestamp")
    return normalize_quote_frame(frame)


def _chain_row(
    snapshot: Any, query: OptionChainQuery, as_of: Any
) -> dict[str, Any] | None:
    """Map one Alpaca ``OptionsSnapshot`` to canonical chain columns."""
    parsed = _parse_occ(snapshot.symbol)
    if parsed is None:
        return None
    _, expiration, right, strike = parsed
    if query.option_kind is not None and query.option_kind.value != right:
        return None
    quote = snapshot.latest_quote
    trade = snapshot.latest_trade
    greeks = snapshot.greeks
    daily = (snapshot.raw_data or {}).get("dailyBar") or {}
    stamp = as_of
    if quote is not None and quote.timestamp is not None:
        stamp = quote.timestamp
    elif trade is not None and trade.timestamp is not None:
        stamp = trade.timestamp
    return {
        "Underlying": query.underlying.symbol,
        "Symbol": snapshot.symbol,
        "Expiration": expiration,
        "Strike": strike,
        "OptionType": right,
        "BidPrice": getattr(quote, "bid_price", float("nan")),
        "AskPrice": getattr(quote, "ask_price", float("nan")),
        "BidSize": getattr(quote, "bid_size", float("nan")),
        "AskSize": getattr(quote, "ask_size", float("nan")),
        "LastPrice": getattr(trade, "price", float("nan")),
        "Volume": daily.get("v", float("nan")),
        "OpenInterest": float("nan"),
        "ImpliedVolatility": getattr(snapshot, "implied_volatility", float("nan")),
        "Delta": getattr(greeks, "delta", float("nan")),
        "Gamma": getattr(greeks, "gamma", float("nan")),
        "Theta": getattr(greeks, "theta", float("nan")),
        "Vega": getattr(greeks, "vega", float("nan")),
        "Rho": getattr(greeks, "rho", float("nan")),
        "Timestamp": stamp,
    }


__all__ = ["AlpacaMarketDataProvider"]
