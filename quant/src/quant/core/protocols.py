"""Shared core re-exports for consumers of the core data/protocol names.

``DataHandlerProtocol`` is the venue's ``DataSourceProtocol`` — the same
``get_data(feed, start, end)`` seam defined once in the venue primitive (core
already depends on venue, never the reverse); this re-export keeps the stable
core name for existing consumers with one definition. ``PositionDict`` lives
in ``quant.utils.positions`` (the leaf). The engine-era ``StrategyProtocol``
is gone: a strategy is validated by ``StrategyBase`` construction, not by a
separate protocol object.
"""

from __future__ import annotations

from quant.utils.positions import PositionDict
from quant.venue.base import DataSourceProtocol as DataHandlerProtocol

# Re-exports made explicit so ruff and static analysis see them as used (a name
# listed in ``__all__`` counts as a use); the live/backtest packages import
# these names from this module.
__all__ = [
    "DataHandlerProtocol",
    "PositionDict",
]
