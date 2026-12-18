"""``StrategyBase.quote_universe``: the venue's quote-prefetch declaration.

A quote-driven strategy knows every instrument it could trade before the first
decision (its candidates are a function of the served bars and its config).
Declaring them lets a venue warm the quote source once, off the decision path.
The base default is empty, so a strategy that prices nothing from quotes needs no
code and a venue without a quote surface ignores the list.
"""

from __future__ import annotations

import pandas as pd

from quant.core.strategy import StrategyBase
from quant.instruments import EquityInstrument
from quant.strategies.example_equity.strategy import ExampleEquityConfig


class _BarsOnly(StrategyBase):
    name = "bars_only"
    venue = "backtest"

    async def fetch(self, venue, *, stop=None, run_start=None):  # pragma: no cover
        if False:
            yield  # pragma: no cover - never dispatched in this test

    def decide(self, data, portfolio):  # pragma: no cover - never dispatched
        return []


def test_default_universe_is_empty() -> None:
    strategy = _BarsOnly(ExampleEquityConfig())
    assert strategy.quote_universe(pd.DataFrame()) == []


def test_strategy_may_declare_its_candidates() -> None:
    class _Quoted(_BarsOnly):
        name = "quoted"

        def quote_universe(self, bars) -> list:
            del bars
            return [EquityInstrument(symbol="X", venue="backtest")]

    assert len(_Quoted(ExampleEquityConfig()).quote_universe(pd.DataFrame())) == 1
