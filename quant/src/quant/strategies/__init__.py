"""Strategy registry and loader.

Strategies are loadable by name through :func:`get_strategy`. The public SDK
ships the built-in reference strategy ``example_equity`` directly; any other
distribution may register additional strategies under the ``quant.strategies``
entry-point group with **no SDK code changes**.

Entry-point schema (in a plugin distribution's ``pyproject.toml``)::

    [project.entry-points."quant.strategies"]
    my_strategy = "my_package.strategy:MyStrategyClass"

The entry-point *name* is the strategy name used with ``get_strategy``; the
entry-point *value* is a ``module:attr`` reference to the strategy class.
Registry lookup order is built-in registry first, then the entry-point group.
Unknown names raise a ``ValueError`` listing the names that are available.

A registration may also declare **how a host builds that strategy**:
:func:`register_strategy` takes an optional ``build`` callable that the host
invokes with its own environment object (the handler a strategy must read, the
client it trades through) and that returns a constructed instance.
:func:`get_builder` reads it back. A strategy that needs nothing injected
registers no builder and hosts construct it with no arguments.
"""

from __future__ import annotations

from quant.strategies._registry import (
    STRATEGY_ENTRY_POINT_GROUP,
    STRATEGY_REGISTRY,
    StrategyBuilder,
    get_builder,
    get_strategy,
    register_strategy,
)
from quant.strategies.example_equity.strategy import (
    ExampleEquityConfig,
    ExampleEquityStrategy,
)

# The reference strategy reads a bar series, so its registration carries the
# construction instruction a host follows: hand it the host's bar handler and
# the config to run on. The builder receives whatever environment object the
# host defines — the live trader passes a ``LiveEnv`` whose ``handler`` is the
# broker-backed handler for the strategy's venue.
register_strategy(
    "example_equity",
    ExampleEquityStrategy,
    build=lambda env: ExampleEquityStrategy(
        env.config or ExampleEquityConfig(), bars=env.handlers["bars"]
    ),
)

__all__ = [
    "STRATEGY_ENTRY_POINT_GROUP",
    "STRATEGY_REGISTRY",
    "ExampleEquityConfig",
    "ExampleEquityStrategy",
    "StrategyBuilder",
    "get_builder",
    "get_strategy",
    "register_strategy",
]
