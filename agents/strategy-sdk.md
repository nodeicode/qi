# Strategy authoring — the strategy-driven surface

A strategy is **one class + one registry line**, and it runs byte-for-byte
identical in backtest and live because it only ever faces
`StrategyBase.run(venue)` (`quant.core.strategy`). You never write a backtest
loop or a live loop; you declare what you trade, own the handlers you read,
write a data entry (`fetch`, an async generator that reads those handlers),
implement the single author body `decide(data, portfolio)`, and the base drives
the loop. The public reference is `example_equity`
(`quant.strategies.example_equity`).

## Invariants (do not break without discussion)

1. **One surface, one author body.** A strategy declares typed `instruments`
   and a `venue` id on its `config` (a `BaseStrategyConfig` subclass) and
   implements `fetch` (yields one `Delivered(data, now, cadence)` per
   decision) + `decide(data, portfolio) -> list[Order]`. The base REJECTS a
   strategy whose `config` is not a `BaseStrategyConfig`, or whose `venue` is
   not registered, at construction. The legacy 3-method contract
   (`calculate_indicators` / `generate_signals` / `manage_trade`) does not
   exist anywhere in the SDK.
2. **Config is the contract.** `config` MUST subclass `BaseStrategyConfig`; an
   invalid config (wrong type, or a bad field value) fails at strategy
   construction — never silently at decision time.
3. **The strategy owns the handlers it reads.** `StrategyBase` has no data
   slot and no `data=` keyword, and the venue serves no data. A strategy that
   reads holds the handler(s) as its own attributes (`self.bars`,
   `self.quotes`, …) and reads them in `fetch`; a strategy needing several
   handlers takes the extra ones through its own constructor. Nothing is
   declared up front — every read names its series at the call site.
4. **A generic host builds it from the registry.** A strategy that needs
   something injected registers a `build=` instruction: a callable that takes
   the host's small environment (`LiveEnv` / `BacktestEnv`) and returns a
   constructed instance. The environment carries the host's named handlers
   (`env.handlers["bars"]`, `env.handlers["quotes"]`, …), so a strategy with
   several of them takes all of them. Nothing is attached to a live instance,
   and a strategy that reads but was built without a handler raises its own
   clear error from `fetch`.
5. **Decisions are typed and clock-free.** `decide` returns typed `Order`
   items only (built with `quant.order.make_order`) — an exit/reduce is an
   opposite-side `Order` sized by the author from the open position. No signal
   strings, no untyped items (rejected loudly). `decide` reads nothing: no data
   read, no poll, no clock. `fetch` is the strategy's own schedule (daily-or-
   longer cadences always run; intraday frames are gated by the venue session
   calendar).
6. **Adjusted bars only.** Decision frames are adjusted bars in both
   environments. `raw_bars` is execution's series, never readable on the live
   decision path.
7. **Sizing is strategy-owned.** The author body sizes from instrument
   contract facts + the injected read-only portfolio (see
   `quant.strategies.sizing` helpers); no SDK-owned sizing exists.

## Extension points

The base drives one loop — `run(venue, stop=)` — in backtest and live
identically; the venue object is the only environment difference. Strategies
extend the loop in two places:

- **`fetch`** — the strategy-authored data entry (async generator). It reads
  the windows it needs from the handlers it holds
  (`self.bars.get_data(instrument, kind, cadence, start, end)`) and yields one
  `Delivered` frame per decision; everything the decision body sees comes from
  those windows.
- **`venue`** — the venue primitive is the replaceable environment (its
  session calendar gates intraday frames, its account access supplies the
  portfolio, its execution client fills orders).

There is no node pipeline, no per-node bodies, and no data-adapter seam:
the venue session gate is intrinsic to running a frame, and a strategy cannot
schedule around a closed market.

## Add a strategy (recipe)

The example below is mirrored by
`quant/tests/extensions/test_strategy_sdk_example.py`, which runs it as a real
backtest:

```python
from dataclasses import dataclass, field
from typing import Any, ClassVar

import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.portfolio import Side
from quant.strategies import STRATEGY_REGISTRY
from quant.utils.strategy_config import BaseStrategyConfig


@dataclass
class DemoMAConfig(BaseStrategyConfig):
    """Framework risk fields + the strategy's own MA windows."""

    PRE_LOAD_DAYS: int = 60
    INITIAL_CAPITAL: float = 100_000.0
    MAX_CONCURRENT_POSITIONS: int = 1
    STOP_LOSS_PERCENT: float = 0.05
    TAKE_PROFIT_PERCENT: float = -1.0      # disabled sentinel
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 60 * 24 * 30
    instruments: list = field(
        default_factory=lambda: [
            EquityInstrument(symbol="SPY", venue="backtest",
                             price_precision=2, lot_size=1),
        ]
    )
    venue: str = "backtest"
    FAST_WINDOW: int = 5
    SLOW_WINDOW: int = 20


class DemoMAStrategy(StrategyBase):
    """Fast>slow → BUY, fast<slow → exit. One registry line; the bar handler
    arrives through this strategy's own constructor keyword."""

    name: ClassVar[str] = "demo_ma"

    def __init__(
        self, config: DemoMAConfig | None = None, *, bars: Any = None
    ) -> None:
        # The handlers this strategy reads are its own attributes — the base
        # has no data slot, so construction takes them directly.
        super().__init__(config or DemoMAConfig())
        self.bars = bars

    async def fetch(self, venue, *, stop=None, run_start=None):
        """Read the daily window from the bound handler and yield one frame
        per bar: the lookback window ending at that bar's close."""
        if self.bars is None:
            raise RuntimeError(
                f"strategy {self.name!r} reads daily bars but no bar handler is bound"
            )
        start = pd.Timestamp("2024-01-02") - pd.Timedelta(days=self.config.PRE_LOAD_DAYS)
        window = self.bars.get_data(
            self.config.instruments[0], "bars", "1d", start, pd.Timestamp("2024-06-28")
        )
        if window is None or window.empty:
            return
        for closed in window.sort_index().index:
            yield Delivered(window.loc[:closed], closed, "1d")

    def decide(self, data, portfolio) -> list:
        """Author body: exit on fast<slow, enter on fast>slow (no position)."""
        if data is None or data.empty:
            return []
        close = data["Close"]
        fast = close.rolling(self.config.FAST_WINDOW).mean()
        slow = close.rolling(self.config.SLOW_WINDOW).mean()
        if len(fast) < 2 or pd.isna(fast.iloc[-1]) or pd.isna(slow.iloc[-1]):
            return []
        out: list = []
        for pos in portfolio.open_positions(self.name):
            if fast.iloc[-1] < slow.iloc[-1]:
                side = Side.SELL if pos.direction > 0 else Side.BUY
                out.append(make_order(self.config.instruments[0], side, pos.qty,
                                      strategy=self.name, tag="fast<slow"))
        if fast.iloc[-1] > slow.iloc[-1] and not portfolio.open_positions(self.name):
            out.append(make_order(self.config.instruments[0], Side.BUY, 100,
                                  strategy=self.name))
        return out


STRATEGY_REGISTRY["demo_ma"] = DemoMAStrategy       # one registry line
```

Steps, in order:

1. Subclass `quant.core.StrategyBase` and declare `name`, `config`,
   `instruments`, `venue`.
2. Give the strategy the handlers it reads: constructor keywords of your own,
   and a `build=` instruction on its registry line so a generic host knows how
   to construct it (`build=lambda env: MyStrategy(env.config,
   bars=env.handlers["bars"])`).
3. Implement `fetch(venue, *, stop=None, run_start=None)` — an async generator
   that reads from those handlers and yields one
   `Delivered(data, now, cadence)` per decision. `run_start` bounds a backtest
   to its run window; live leaves it `None`.
4. Implement `decide(data, portfolio)` — evaluate the portfolio's open
   positions for exits (opposite-side `Order`s), generate entries from the
   delivered frame, size from instrument facts + the portfolio, and return
   typed `Order` items.
5. Register it: `STRATEGY_REGISTRY["my_strategy"] = MyStrategy` (built-in
   registry) or the `quant.strategies` entry-point group — one line, no fork.

The backtester hands a strategy its handlers automatically: `Backtester(...,
data_handler=<any handler with get_data>)` builds a per-run replay handler and
passes it to `strategy_build`, so the same strategy runs unchanged in research.

See `example_equity/strategy.py` and `docs/extensibility.md`.
