r"""Strategy base surface — folded into the strategy primitive.

The strategy class is ``quant.core.StrategyBase`` (the counted strategy
primitive): one class owning the whole pipeline via ``fetch(now, venue)``
(data entry), ``decide(data, portfolio) -> list[Order]`` (author body), and
``run(venue, source)`` (the decision loop). ``quant.strategies`` is the
terminal alpha package: alpha strategies subclass ``StrategyBase`` directly
and this module is a stable re-export so existing imports of ``Strategy``
keep resolving while the terminal package preserves its layering.

The 3-method contracted surface (separate indicator / signal / manage
methods) no longer exists anywhere in the SDK; every strategy uses the one
fetch/decide surface.
"""

from __future__ import annotations

from quant.core.strategy import Delivered, StrategyBase

#: Folded base: `Strategy` is the strategy primitive, re-exported here for
#: terminal-package import compatibility (alpha strategies subclass
#: ``StrategyBase``).
Strategy = StrategyBase

__all__ = ["Delivered", "Strategy", "StrategyBase"]
