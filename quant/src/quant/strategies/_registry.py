"""Strategy registry: strategy name → class, plus how a host builds that class.

A strategy is resolvable by name in two ways: a built-in registration in this
package, or an entry point published by any installed distribution under the
``quant.strategies`` group (no SDK code change needed)::

    [project.entry-points."quant.strategies"]
    my_strategy = "my_package.strategy:MyStrategyClass"

The entry-point *name* is the strategy name; the *value* is a ``module:attr``
reference to the class, loaded lazily. Lookup order is built-in first, then the
entry-point group; an unknown name raises a ``ValueError`` listing the names
that are available.

A registration may also carry a **builder**: a callable that takes the
environment object a host hands over and returns a constructed strategy
instance. A host that builds strategies it did not write (a deployment host reads
its configured basket by name) resolves the builder here and follows it, so a
strategy needing a collaborator injected at construction declares how to
construct it next to its name instead of leaving the host to guess. A strategy
that needs nothing injected registers no builder and the host constructs it
with ``cls()``.
"""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import entry_points
from typing import Any

from quant.core import StrategyBase

#: ``environment -> strategy instance`` — a host's instruction for building one.
StrategyBuilder = Callable[[Any], StrategyBase]

# The entry-point group under which plugin distributions register strategies.
STRATEGY_ENTRY_POINT_GROUP = "quant.strategies"

# Built-in strategies, resolvable without any installed entry points. The
# reference strategy is also published under the entry-point group by this
# SDK's own pyproject so the group is exercised end-to-end.
STRATEGY_REGISTRY: dict[str, type[StrategyBase]] = {}

# Per-name construction instructions for hosts that build strategies: the value
# receives the host's environment object and returns one strategy instance.
_STRATEGY_BUILDERS: dict[str, StrategyBuilder] = {}


def register_strategy(
    name: str,
    cls: type[StrategyBase],
    *,
    build: StrategyBuilder | None = None,
) -> None:
    """Register ``cls`` under ``name``, optionally with how a host builds it.

    ``build`` is the construction instruction a host follows: it receives the
    host's environment object — whatever that host exposes to a strategy at
    construction time — and returns the strategy instance. Pass ``None`` for a
    strategy that needs no injected collaborator; a host then constructs it
    with no arguments. Registering an existing name replaces both the class and
    the builder.
    """
    STRATEGY_REGISTRY[name] = cls
    if build is None:
        _STRATEGY_BUILDERS.pop(name, None)
    else:
        _STRATEGY_BUILDERS[name] = build


def get_builder(name: str) -> StrategyBuilder | None:
    """The registered builder for ``name``, or ``None`` when it needs none.

    A ``None`` result means the strategy constructs with no arguments; it is
    not an error, and a host that has no environment to pass uses that path.
    """
    return _STRATEGY_BUILDERS.get(name)


def _entry_point_strategy(name: str) -> type[StrategyBase] | None:
    """Return the strategy class registered under ``name`` via an entry point.

    Returns ``None`` when no entry point matches. The matching entry point's
    value is a ``module:attr`` reference that is loaded lazily.
    """
    for ep in entry_points(group=STRATEGY_ENTRY_POINT_GROUP):
        if ep.name == name:
            return ep.load()
    return None


def _available_strategies() -> list[str]:
    """Sorted strategy names resolvable from built-ins and the entry-point group."""
    names = set(STRATEGY_REGISTRY)
    names.update(ep.name for ep in entry_points(group=STRATEGY_ENTRY_POINT_GROUP))
    return sorted(names)


def get_strategy(name: str) -> type[StrategyBase]:
    """Resolve the strategy class registered under ``name``.

    Resolution order: the built-in registry first, then the
    ``quant.strategies`` entry-point group (any installed plugin distribution).
    An unknown name raises a ``ValueError`` listing the available names.
    """
    strategy = STRATEGY_REGISTRY.get(name)
    if strategy is None:
        strategy = _entry_point_strategy(name)
    if strategy is None:
        available = ", ".join(_available_strategies())
        raise ValueError(
            f"Strategy '{name}' not found. Available strategies: {available}"
        )
    return strategy
