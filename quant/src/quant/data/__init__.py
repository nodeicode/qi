"""Data-source registry and discovery.

Data sources are registered and discovered by name through one registry: a
strategy or engine asks for a source by name and the registry resolves it,
keeping the choice of data backend data-driven rather than woven into call
sites. ``get_datasource(name)`` resolves a data source by name — the built-in
``alpaca`` (live) and ``backtest`` handlers, or any extra distribution
registering under the ``quant.datasources`` entry-point group. Importing this
package never imports alpaca or the terminal ``quant.backtest`` package; both
built-ins are resolved lazily on request (spec: data-source registration and
discovery).
"""

from quant.data._registry import (
    datasource_offers,
    find_sources,
    get_datasource,
    register_datasource,
)
from quant.data.quotes import (
    QUOTE_COLUMNS,
    Quote,
    QuoteMissingError,
    QuoteSource,
    empty_quote_frame,
    newest_quote,
    resolve_quotes,
)
from quant.data.subscription import (
    BARS_COLUMNS,
    Datatype,
    Subscription,
    normalize_bars_frame,
)
from quant.data.synthetic_data_handler import SyntheticDataHandler

__all__ = [
    "BARS_COLUMNS",
    "QUOTE_COLUMNS",
    "Datatype",
    "Quote",
    "QuoteMissingError",
    "QuoteSource",
    "Subscription",
    "SyntheticDataHandler",
    "datasource_offers",
    "empty_quote_frame",
    "find_sources",
    "get_datasource",
    "newest_quote",
    "normalize_bars_frame",
    "register_datasource",
    "resolve_quotes",
]
