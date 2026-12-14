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

from typing import Any, Protocol, runtime_checkable

from quant.utils.strategy_config import BaseStrategyConfig

# ---------------------------------------------------------------------------
# Live strategy — satisfied by every strategy after load_strategies() runs.
# strategy_loader.load_strategies() stamps per-instance identity fields:
#   name        : "<strategy_name>_<client_name>"  (unique instance key)
#   env         : "paper" | "prod"
#   client_name : registered broker client key
#   venue       : the declared venue id (class attr or config.venue)
# ``config`` is the strategy's own ``BaseStrategyConfig`` subclass (loaded at
# construction, optionally merged with loader-supplied overrides) — pass it
# directly to core helpers (no ``object`` erasure). The strategy surface
# itself is ``StrategyBase`` (fetch/decide/run, see ``quant.core.strategy``);
# this protocol adds the loader-stamped live-identity fields.
# ---------------------------------------------------------------------------


@runtime_checkable
class LiveStrategyProtocol(Protocol):
    """Interface for live strategy instances used across the live module.

    Carries the ``StrategyBase`` surface (``fetch`` / ``decide`` / ``run``
    plus ``name`` / ``config`` / ``instruments`` / ``venue``) and the
    loader-stamped live identity fields (``env`` / ``client_name``).
    """

    name: str
    env: str
    client_name: str
    config: BaseStrategyConfig
    instruments: list[Any]
    venue: str

    async def fetch(
        self, venue: Any, *, stop: Any | None = None, run_start: Any | None = None
    ) -> Any:
        raise NotImplementedError

    async def run(
        self, venue: Any, *, stop: Any | None = None, run_start: Any | None = None
    ) -> list[dict[str, Any]]:
        raise NotImplementedError

    def decide(self, data: object, portfolio: object) -> list[Any]:
        raise NotImplementedError
