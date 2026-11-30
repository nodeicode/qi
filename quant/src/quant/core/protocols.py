from typing import Any, Protocol, runtime_checkable

from quant.utils.positions import (
    PositionDict,  # noqa: F401  (re-exported for consumers)
)
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue.base import (
    DataSourceProtocol as DataHandlerProtocol,  # noqa: F401 (re-exported)
)

# ─────────────────────────────────────────────────────────────────────────────
# Strategy Protocol — catches bad strategies at construction time
# ─────────────────────────────────────────────────────────────────────────────


@runtime_checkable
class StrategyProtocol(Protocol):
    """Declarative strategy surface (spec `strategy-authoring`).

    A strategy declares its typed instruments, data subscriptions, and venue,
    then implements a single author body ``decide(events, portfolio)`` that
    BOTH generates entries and evaluates the portfolio's existing open
    positions for exits. It returns typed ``Order``/exit intents — no signal
    strings or 3-method contracted ``calculate_indicators`` /
    ``generate_signals`` / ``manage_trade`` surface appears here.
    """

    name: str
    config: BaseStrategyConfig
    instruments: list[Any]
    subscriptions: list[Any]
    venue: str

    # ``events`` and ``portfolio`` are the engine-injected author surfaces; a
    # strategy types them locally, so the protocol keeps them structural. The
    # concrete decision items a body returns are ``Order``/exit intents, but the
    # protocol leaves the element type as ``Any`` because authors extend locally.
    def decide(self, events: object, portfolio: object) -> list[Any]: ...


# The strategy-facing ``DataHandlerProtocol`` is the same get_data(subscription,
# ...) surface as the venue's ``DataSourceProtocol``. It is defined once in the
# venue primitive (the engine already depends on venue, never the reverse); this
# re-export keeps the core name for existing consumers with one definition.


# DataHandlerProtocol is imported above (alias of quant.venue.base.DataSourceProtocol)
