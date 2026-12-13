"""
Runtime-checkable Protocols for the live-trading module (``quant.live``).

These protocols replace ``Any`` in function signatures so the type checker
can verify call sites while keeping the code decoupled from concrete
implementation classes.

Usage
-----
    from quant.live.protocols import LiveStrategyProtocol
"""

from __future__ import annotations

from collections.abc import Coroutine
from typing import Any, Protocol, runtime_checkable

from quant.utils.strategy_config import BaseStrategyConfig

# ---------------------------------------------------------------------------
# Live strategy — satisfied by every strategy after load_strategies() runs.
# strategy_loader.load_strategies() stamps per-instance identity fields:
#   name        : "<strategy_name>_<client_name>"  (unique instance key)
#   env         : "paper" | "prod"
#   client_name : registered broker client key
# The contract is the ``StrategyBase`` surface (fetch/decide/run) — the
# strategy owns the whole decision pipeline; the live trader only supplies the
# venue + delivery stamps. ``config`` is the strategy's own
# ``BaseStrategyConfig`` subclass (loaded at construction, optionally merged
# with loader-supplied overrides).
# ---------------------------------------------------------------------------


@runtime_checkable
class LiveStrategyProtocol(Protocol):
    """A live strategy instance: the ``StrategyBase`` surface + stamped runtime
    identity (name/env/client_name) and its own config.

    ``fetch(now, venue)`` publishes the settled frames `decide` needs at the
    strategy's own cadence; ``decide(data, portfolio)`` returns typed
    ``Order`` s; ``run(venue, source)`` owns the whole pipeline (queue → venue
    session gate → decide → submit → decision record). The stamped identity
    fields are assigned by ``strategy_loader.load_strategies`` per (strategy,
    client) pair.
    """

    name: str
    env: str
    client_name: str
    venue: str
    config: BaseStrategyConfig

    def fetch(self, now: object, venue: object) -> None:
        raise NotImplementedError

    def decide(self, data: object, portfolio: object) -> list[Any]:
        raise NotImplementedError

    def run(
        self, venue: object, source: object = None
    ) -> Coroutine[Any, Any, list[dict[str, Any]]]:
        raise NotImplementedError
