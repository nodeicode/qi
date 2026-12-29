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

Each handler is a concrete source, not an implementation of a shared
interface: a strategy is free to call whatever the handler its host injected
offers. The built-ins expose two surfaces over the same series — ``feed``
pushes one decision frame per settled bar, ``get_data`` pulls a research
window — and live and backtest handlers answer both with the same bar shape
and closed-bar rule. Data lives in this leaf rather than on the venue because
a venue is identity, session, account and execution only.
"""

from quant.data._registry import (
    datasource_offers,
    find_sources,
    get_datasource,
    register_datasource,
)
from quant.data.bars import BARS_COLUMNS, validate_bars
from quant.data.synthetic_data_handler import SyntheticDataHandler

__all__ = [
    "BARS_COLUMNS",
    "SyntheticDataHandler",
    "datasource_offers",
    "find_sources",
    "get_datasource",
    "register_datasource",
    "validate_bars",
]
