# Strategy authoring — the strategy-driven surface

A strategy is **one class + one registry line**, and it runs byte-for-byte
identical in backtest and live because it only ever faces
`StrategyBase.run(venue)` (`quant.core.strategy`). You never write a backtest
loop or a live loop; you declare the venue you trade through and its
instruments, own the handlers you read, write a data entry (`fetch`, an async
generator that reads those handlers), implement the single author body
`decide(data, portfolio)`, and the base drives the loop. The public reference is
`example_equity` (`quant.strategies.example_equity`).

## Invariants (do not break without discussion)

1. **One surface, one author body.** A strategy subclasses
   `quant.core.StrategyBase` and implements `fetch` (an async generator yielding
   one `Delivered(data, now, cadence)` per decision) + `decide(data,
   portfolio) -> list[Order]`. The legacy 3-method contract
   (`calculate_indicators` / `generate_signals` / `manage_trade`) does not
   exist anywhere in the SDK.
2. **The declared venue is an argument or a class attribute.** `StrategyBase`
   validates a venue id — passed as `venue=` to the base constructor, or set as
   a class attribute before construction — against the venue registry, and
   fails with the registered ids when it is unknown. It never derives the venue
   from a config object it would have to guess at.
3. **Config is the strategy's own object.** `StrategyBase` stores whatever a
   strategy assigns to `self.config` and reads no field of it: there is no base
   config class, no schema to conform to, and no field the base can silently
   assume. Declare your own dataclass in your strategy's package, validate it in
   its own `__post_init__`, and read it only from your own code.
   `example_equity`'s `ExampleEquityConfig` is the worked example.
4. **The strategy owns the handlers it reads.** `StrategyBase` has no data
   slot and no `data=` keyword, and the venue serves no data. A strategy that
   reads holds the handler(s) as its own attributes (`self.bars`,
   `self.quotes`, …) and reads them in `fetch`; a strategy needing several
   handlers takes the extra ones through its own constructor. Nothing is
   declared up front — every read names its series at the call site.
5. **Handlers arrive at construction.** A host injects them through the
   strategy's own constructor keywords (`bars=handler`); nothing is attached to
   a constructed instance, so a strategy is never half-wired while it runs. A
   strategy that reads but was built without a handler raises its own clear
   error from `fetch`.
6. **The registry names strategies; the host composes them.** `get_strategy(name)`
   resolves a built-in registration or a `quant.strategies` entry point, and a
   registration may carry a `build=` instruction (a callable taking the host's
   environment and returning a constructed instance). Nothing in the SDK calls
   that instruction today: a backtest composes through `strategy_build`, and a
   live host constructs its strategies itself (see `agents/live-trading.md`).
7. **Decisions are typed and clock-free.** `decide` returns typed `Order`
   items only (built with `quant.order.make_order`) — an exit/reduce is an
   opposite-side `Order` sized by the author from the open position. No signal
   strings, no untyped items (rejected loudly). `decide` reads nothing: no data
   read, no poll, no clock. `fetch` is the strategy's own schedule (daily-or-
   longer cadences always run; intraday frames are gated by the venue session
   calendar).
8. **Adjusted bars only.** Decision frames are adjusted bars in both
   environments. `raw_bars` is execution's series, never readable on the live
   decision path.
9. **Sizing is strategy-owned.** The author body sizes from instrument
   contract facts + the injected read-only portfolio (see
   `quant.strategies.sizing` helpers); no SDK-owned sizing exists.

## Extension points

The base drives one loop — `run(venue, stop=)` — in backtest and live
identically; the venue object and the handlers the host injected are the only
environment differences. Strategies extend the loop in two places:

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

The example below is the same shape as the one
`quant/tests/extensions/test_strategy_sdk_example.py` runs as a real backtest,
and its printed count is what it printed when executed against this tree. It
declares its own config dataclass, takes its bar handler through its own
constructor, declares its venue with `venue=`, and is resolvable by name after
one registry line:

```python
from dataclasses import dataclass, field
from typing import ClassVar

import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.data import SyntheticDataHandler
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.portfolio import Side
from quant.strategies import STRATEGY_REGISTRY


def _instrument() -> EquityInstrument:
    """The one equity instrument this strategy trades."""
    return EquityInstrument(
        symbol="SPY", venue="backtest", price_precision=2, lot_size=1
    )


@dataclass
class DemoMAConfig:
    """This strategy's own config: the base stores it and reads no field."""

    PRE_LOAD_DAYS: int = 60
    INITIAL_CAPITAL: float = 100_000.0
    instruments: list = field(default_factory=lambda: [_instrument()])
    venue: str = "backtest"
    FAST_WINDOW: int = 5
    SLOW_WINDOW: int = 20


class DemoMAStrategy(StrategyBase):
    """Fast>slow -> BUY, fast<slow -> exit.

    The bar handler arrives through this strategy's own constructor keyword;
    the declared venue is the one its orders route on.
    """

    name: ClassVar[str] = "demo_ma"

    def __init__(self, config=None, *, bars=None) -> None:
        self.config = config or DemoMAConfig()
        super().__init__(venue=self.config.venue)
        self.bars = bars

    async def fetch(self, venue, *, stop=None, run_start=None):
        """Read the served daily grid and yield one frame per closed bar.

        `venue` is taken for the session gate and fill routing only — it
        serves no data, so every read names its series on `self.bars`.
        """
        if self.bars is None:
            raise RuntimeError(
                f"strategy {self.name!r} reads daily bars but was constructed "
                "without a bar handler; build it with bars=<handler>"
            )
        start = pd.Timestamp("2024-01-02") - pd.Timedelta(
            days=self.config.PRE_LOAD_DAYS
        )
        window = self.bars.get_data(
            self.config.instruments[0],
            "bars",
            "1d",
            start,
            pd.Timestamp("2024-06-28"),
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
                # An exit is the opposite-side order at the open qty, reason
                # on `tag` — no separate exit-intent type.
                side = Side.SELL if pos.direction > 0 else Side.BUY
                out.append(
                    make_order(
                        self.config.instruments[0],
                        side,
                        pos.qty,
                        strategy=self.name,
                        tag="fast<slow",
                    )
                )
        if fast.iloc[-1] > slow.iloc[-1] and not portfolio.open_positions(self.name):
            out.append(
                make_order(
                    self.config.instruments[0], Side.BUY, 100, strategy=self.name
                )
            )
        return out


STRATEGY_REGISTRY["demo_ma"] = DemoMAStrategy  # one registry line

cfg = DemoMAConfig()
bt = Backtester(
    None,
    "2024-01-02",
    "2024-06-28",
    "SPY",
    initial_capital=cfg.INITIAL_CAPITAL,
    preload_days=cfg.PRE_LOAD_DAYS,
    data_handler=SyntheticDataHandler(),
    strategy_build=lambda env: DemoMAStrategy(cfg, bars=env.handlers["bars"]),
)
trades = bt.run_backtest()
print("trade-log rows:", len(trades))   # 2
```

Steps, in order:

1. Subclass `quant.core.StrategyBase` and declare `name`; declare `venue`
   either as a class attribute or (as here) through `config` → `venue=`.
2. Give the strategy the handlers it reads: constructor keywords of your own,
   which a host (or the backtester's `strategy_build`) fills at construction.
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

See `example_equity/strategy.py` (and its `config.py`) and
`docs/extensibility.md`.
