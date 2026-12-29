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

The package also owns the read port itself: ``DataSourceProtocol`` (from
``quant.data.base``) is the one contract any source a strategy reads must
satisfy, and it lives here rather than on the venue because a venue is
identity, session, account and execution only.
"""

from quant.data._registry import (
    datasource_offers,
    find_sources,
    get_datasource,
    register_datasource,
)
from quant.data.bars import BARS_COLUMNS, validate_bars
from quant.data.base import DataSourceProtocol
from quant.data.synthetic_data_handler import SyntheticDataHandler

__all__ = [
    "BARS_COLUMNS",
    "DataSourceProtocol",
    "SyntheticDataHandler",
    "datasource_offers",
    "find_sources",
    "get_datasource",
    "register_datasource",
    "validate_bars",
]
