"""Data handlers and the shape a read returns.

A handler is a plain object exposing ``get_data(instrument, kind, cadence,
start, end)`` and the ``kinds`` vocabulary it answers — no protocol class to
subclass and no name registry to register with. A host constructs the handler
it wants and injects it into the strategy that reads it, so one strategy may
read bars from one handler and quotes from another without the two agreeing on
a common interface.

``BARS_COLUMNS`` and ``validate_bars`` are the one canonical bar-frame shape
every bars handler answers with; ``_times`` normalizes timestamps to the
tz-naive UTC boundary the decision path uses.
"""

from quant.data.bars import BARS_COLUMNS, validate_bars
from quant.data.synthetic_data_handler import SyntheticDataHandler

__all__ = [
    "BARS_COLUMNS",
    "SyntheticDataHandler",
    "validate_bars",
]
