from __future__ import annotations

from quant.utils.positions import PositionDict
from quant.venue.base import DataSourceProtocol as DataHandlerProtocol

# Re-exports made explicit so ruff and static analysis see them as used (a name
# listed in ``__all__`` counts as a use); the live package imports DataHandler-
# Protocol / PositionDict from this module.

__all__ = [
    "DataHandlerProtocol",
    "PositionDict",
]

# The strategy-facing ``DataHandlerProtocol`` is the same get_data(subscription,
# ...) surface as the venue's ``DataSourceProtocol``. It is defined once in the
# venue primitive (strategies depend on venue, never the reverse); this
# re-export keeps the core name for existing consumers with one definition.
