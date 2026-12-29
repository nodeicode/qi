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

A source here is a plain object exposing ``get_data(instrument, kind, cadence,
start, end)`` and the ``kinds`` vocabulary it answers; there is no shared
protocol class to subclass or conform to. Each strategy holds the handlers it
reads as its own attributes, so one strategy may read bars from one source and
quotes from another without the two agreeing on a common interface.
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
