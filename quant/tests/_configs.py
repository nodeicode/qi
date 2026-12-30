"""Strategy configs for tests that are not about one specific strategy.

``StrategyBase`` stores whatever config object a strategy hands it and reads
only the two declarations it needs to route an order — ``instruments`` and
``venue``. A test exercising a seam (the session gate, venue flow, the
declarative surface, handler injection) therefore owns its own trivial config
here instead of borrowing the reference strategy's, which is scoped to
``quant.strategies.example_equity``.

A test that needs more than the declarations passes it as a keyword and it
lands on the instance as a plain attribute.
"""

from __future__ import annotations

from typing import Any


class FakeStrategyConfig:
    """A minimal strategy config: the two declarations, plus any extra knobs."""

    def __init__(
        self,
        *,
        instruments: list[Any] | None = None,
        venue: str = "backtest",
        **extras: Any,
    ) -> None:
        self.instruments = list(instruments or [])
        self.venue = venue
        for name, value in extras.items():
            setattr(self, name, value)
