"""Venue primitive — the #2 counted primitive.

One swap-able unit that is simultaneously the "broker" and the "market session"
a strategy trades through: identity + session/calendar state + account access +
execution client. A venue is not a data source — each strategy owns the
concrete handler its host injected and calls it directly; there is no shared
data interface the venue could hand over.
``AlpacaVenue`` is the live default; ``BacktestVenue`` answers from the
simulation timeline (determinism). Timezone lives inside the adapters; the
decision boundary is naive-UTC (``to_utc_naive``).
"""

from quant.venue._registry import (
    register_venue,
    registered_venues,
    venue_by_name,
    venue_registered,
)
from quant.venue.alpaca import AlpacaCalendar, AlpacaVenue
from quant.venue.backtest import BacktestExecutionClient, BacktestVenue
from quant.venue.base import (
    DEFAULT_CLOSE,
    DEFAULT_OPEN,
    BaseVenue,
    CalendarProtocol,
    ExecutionClientProtocol,
    SessionDay,
    Venue,
    to_utc_naive,
)
from quant.venue.live import FillReport, LiveExecutionClient

__all__ = [
    "DEFAULT_CLOSE",
    "DEFAULT_OPEN",
    "AlpacaCalendar",
    "AlpacaVenue",
    "BacktestExecutionClient",
    "BacktestVenue",
    "BaseVenue",
    "CalendarProtocol",
    "ExecutionClientProtocol",
    "FillReport",
    "LiveExecutionClient",
    "SessionDay",
    "Venue",
    "register_venue",
    "registered_venues",
    "to_utc_naive",
    "venue_by_name",
    "venue_registered",
]
