"""Alpaca quote provider for the generic quote surface.

The vendor adapter owns exactly the vendor-specific parts: the endpoint calls
and the OCC contract-symbol spelling.  Selection (at-or-before, usable-row,
age bound) stays in :mod:`quant.data.quotes`, so a historical source and this
live source share one contract.
"""

from __future__ import annotations

import logging
from typing import Any

import pandas as pd

from quant.data.quotes import QUOTE_COLUMNS, QuoteSource, empty_quote_frame
from quant.instruments import Instrument, OptionInstrument


def occ_symbol(ticker: str, strike: float, expiration: str, opt_type: str) -> str:
    """OCC/Alpaca option symbol: ``ROOT + YYMMDD + C/P + strike*1000``.

    The one place the vendor contract spelling lives.  ``expiration`` may be
    ``YYYY-MM-DD`` / ``YYYYMMDD`` / a date; it is normalized to eight digits.
    """
    cp = "C" if str(opt_type).lower() in ("c", "call") else "P"
    exp = str(expiration).replace("-", "")[:8]
    return (
        f"{str(ticker).upper()}{exp[2:4]}{exp[4:6]}{exp[6:8]}"
        f"{cp}{round(float(strike) * 1000):08d}"
    )


def _one_row(bid: float, ask: float, timestamp: Any) -> pd.DataFrame:
    """One canonical quote row, or the shared empty frame when unusable."""
    if bid <= 0.0 or ask <= 0.0:
        return empty_quote_frame()
    return pd.DataFrame(
        [
            {
                "bid": bid,
                "ask": ask,
                "mid": (bid + ask) / 2.0,
                "timestamp": timestamp,
            }
        ],
        columns=pd.Index(list(QUOTE_COLUMNS)),
    )


class AlpacaQuoteSource(QuoteSource):
    """Latest consolidated quotes from Alpaca's stock/option data clients.

    ``option_client`` is required; ``stock_client`` is optional so a data-only
    venue without equity quotes still resolves options.  A missing or
    non-positive quote resolves to an empty frame, which the shared resolver
    reports as the usual missing-instrument abort — never a fabricated price.
    """

    def __init__(
        self,
        option_client: Any,
        *,
        stock_client: Any = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self._option_client = option_client
        self._stock_client = stock_client
        self._logger = logger or logging.getLogger(
            f"{__name__}.{self.__class__.__name__}"
        )

    def resolve(
        self, instrument: Instrument, asof: pd.Timestamp | None = None
    ) -> pd.DataFrame:
        """Resolve one instrument's latest quote (a live quote is inherently now)."""
        del asof
        if isinstance(instrument, OptionInstrument):
            return self._resolve_option(instrument)
        return self._resolve_equity(instrument)

    def _resolve_option(self, instrument: OptionInstrument) -> pd.DataFrame:
        underlying = getattr(instrument, "underlying", None)
        ticker = str(getattr(underlying, "symbol", instrument.symbol))
        symbol = occ_symbol(
            ticker,
            float(instrument.strike or 0.0),
            str(instrument.expiration or ""),
            str(instrument.option_kind or ""),
        )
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
            return empty_quote_frame()
        return _one_row(
            float(getattr(quote, "bid_price", 0.0) or 0.0),
            float(getattr(quote, "ask_price", 0.0) or 0.0),
            getattr(quote, "timestamp", None),
        )

    def _resolve_equity(self, instrument: Instrument) -> pd.DataFrame:
        if self._stock_client is None:
            return empty_quote_frame()
        from alpaca.data.requests import StockLatestQuoteRequest  # noqa: PLC0415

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
            return empty_quote_frame()
        return _one_row(
            float(getattr(quote, "bid_price", 0.0) or 0.0),
            float(getattr(quote, "ask_price", 0.0) or 0.0),
            getattr(quote, "timestamp", None),
        )


__all__ = ["AlpacaQuoteSource", "occ_symbol"]
