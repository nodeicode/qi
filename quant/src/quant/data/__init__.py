"""Data-source registry and discovery.

Data sources are registered and discovered by name through one registry: a
strategy or engine asks for a source by name and the registry resolves it,
keeping the choice of data backend data-driven rather than woven into call
sites. ``get_datasource(name)`` resolves a data source by name — the built-in
``alpaca`` / ``databento`` (live) and ``backtest`` handlers, or any extra
distribution registering under the ``quant.datasources`` entry-point group.
The package also exposes the typed subscription surface and the canonical
shapes for bars, quotes, spreads, option chains, and order books. Importing
this package never imports alpaca, databento, or the terminal
``quant.backtest`` package; the built-ins are resolved lazily on request
(spec: data-source registration and discovery).
"""

from quant.data._registry import (
    datasource_offers,
    find_sources,
    get_datasource,
    register_datasource,
)
from quant.data.market_data import (
    OPTION_CHAIN_COLUMNS,
    ORDER_BOOK_COLUMNS,
    QUOTE_COLUMNS,
    SPREAD_COLUMNS,
    DataCapabilityError,
    MarketDataCapabilities,
    OptionChainQuery,
    UnsupportedDatatypeError,
    normalize_option_chain_frame,
    normalize_order_book_frame,
    normalize_quote_frame,
    normalize_spread_frame,
)
from quant.data.spreads import SpreadLeg, SpreadSpec, compose_spread_quotes
from quant.data.subscription import (
    BARS_COLUMNS,
    Datatype,
    Subscription,
    normalize_bars_frame,
)
from quant.data.synthetic_data_handler import SyntheticDataHandler

__all__ = [
    "BARS_COLUMNS",
    "OPTION_CHAIN_COLUMNS",
    "ORDER_BOOK_COLUMNS",
    "QUOTE_COLUMNS",
    "SPREAD_COLUMNS",
    "DataCapabilityError",
    "Datatype",
    "MarketDataCapabilities",
    "OptionChainQuery",
    "SpreadLeg",
    "SpreadSpec",
    "Subscription",
    "SyntheticDataHandler",
    "UnsupportedDatatypeError",
    "compose_spread_quotes",
    "datasource_offers",
    "find_sources",
    "get_datasource",
    "normalize_bars_frame",
    "normalize_option_chain_frame",
    "normalize_order_book_frame",
    "normalize_quote_frame",
    "normalize_spread_frame",
    "register_datasource",
]
