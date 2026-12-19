"""Provider contract behind the market-data datatypes.

The handler owns caching, timestamp normalization, and subscription routing;
a provider owns only the vendor call and the column mapping into the canonical
shapes. That split is what lets Alpaca and Databento answer the same
``get_data`` call while keeping vendor SDK types out of strategy code.

A provider must raise :class:`~quant.data.market_data.DataCapabilityError` for
a datatype/instrument combination it cannot honestly publish (for example an
Alpaca Level-2 book) — never return a differently-shaped or empty frame in its
place, because an empty frame is indistinguishable from a quiet market.
"""

from __future__ import annotations

from typing import Protocol

import pandas as pd

from quant.data.market_data import MarketDataCapabilities, OptionChainQuery
from quant.instruments import Instrument


class MarketDataProvider(Protocol):
    """Vendor adapter for quotes, option chains, and order books."""

    name: str

    def capabilities(self) -> MarketDataCapabilities:
        """Declare the datatypes/instrument classes this provider supports."""
        raise NotImplementedError

    def quotes(
        self,
        instrument: Instrument,
        start,
        end,
        *,
        feed: str | None = None,
        latest: bool = False,
    ) -> pd.DataFrame:
        """Return top-of-book quotes in canonical quote shape."""
        raise NotImplementedError

    def option_chain(
        self,
        query: OptionChainQuery,
        *,
        feed: str | None = None,
    ) -> pd.DataFrame:
        """Return one option-chain cross-section in canonical chain shape."""
        raise NotImplementedError

    def order_book(
        self,
        instrument: Instrument,
        start,
        end,
        *,
        depth: int = 1,
        feed: str | None = None,
    ) -> pd.DataFrame:
        """Return depth rows in canonical long order-book shape."""
        raise NotImplementedError


__all__ = ["MarketDataProvider"]
