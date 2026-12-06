# Strategy authoring — `Strategy` + `decide(events, portfolio)` + the registry

A strategy is **one class + one registry line**, and it runs byte-for-byte
identical in backtest and live because it only ever faces the shared engine in
`quant.core.engine.TradingEngine`. You never write a backtest loop or a live
loop; you declare what the strategy trades and how it reacts to delivered bars,
and the engine + venue seam do the rest. The public reference is
`quant.strategies.example_equity`.

## Surface — declare + react

Strategy authoring is the declarative `Strategy` base class in
`quant/strategies/base.py`. A strategy declares:

- **`config`** — a `BaseStrategyConfig` subclass (framework risk/execution
  fields the author body reads) carrying the declarative declarations.
- **`name`** — a human-readable strategy name (registry key / log prefix).
- **`instruments`** — the typed instruments the strategy trades (contract facts
  such as `price_precision` / `lot_size` live on each instrument).
- **`subscriptions`** — `(instrument, datatype, cadence)` tuples the engine
  serves closed bars for (e.g. `(SPY instrument, Datatype.BARS, "1h")`).
- **`venue`** — a registered venue id the strategy's orders route to
  (e.g. `"backtest"`).

Then it implements **one author body**:

```python
def decide(events, portfolio) -> list:
```

`decide` BOTH generates entries from the delivered bars AND evaluates the
portfolio's existing open positions for exits. `events` are closed bars served
for the declared subscriptions; `portfolio` is the injected read-only portfolio
holding this strategy's open positions. It returns a list of typed decision
items: `Order`s built through `make_order(instrument, side, qty, ...)`
(`quant.order`) and/or `ExitIntent`s (from `quant.strategies.base`) naming an
open position to exit. An empty list means do nothing. Sizing is the author
body's own job — it sizes from instrument contract facts + the portfolio; no
engine/registry-owned sizing exists on this surface.

The base `Strategy` provides `name`/`instruments`/`subscriptions`/`venue` and
validates the declared venue id at construction (an unknown id raises a
`ValueError` listing the registered ids). Its `decide` raises
`NotImplementedError`, so a subclass that forgets to override it fails loudly.

There is **no** three-method indicator/signal/manage contract and **no**
server-side signal pipeline. Cadence is per-subscription (the engine serves closed bars at the
declared cadence), not driven by `INTERVAL`/`MANAGE_INTERVAL` gates.

## Where it lives

| Path | Responsibility |
|---|---|
| `quant/src/quant/strategies/__init__.py` | `get_strategy(name)` — resolves built-ins then the `quant.strategies` entry-point group; `STRATEGY_REGISTRY` |
| `quant/src/quant/strategies/base.py` | `Strategy` base (declarations + venue validation) and `ExitIntent` |
| `quant/src/quant/strategies/example_equity/` | the reference strategy (declarative, moving-average crossover) |
| `quant/src/quant/utils/strategy_config.py` | `BaseStrategyConfig` (field validation) |
| `quant/src/quant/order.py` | `Order` + `make_order` (typed decision items) |
| `quant/tests/backtest/test_golden_example_equity.py` | golden replay guarding `example_equity` determinism |

Registering under the `quant.strategies` **entry-point group** (in your own
distribution's `pyproject.toml`) makes a strategy resolvable by name with **no
SDK change**.

## Quickstart — add a strategy

The reference `quant.strategies.example_equity` (`strategies/example_equity/
strategy.py`) is the canonical, runnable template. It declares a typed
`EquityInstrument("SPY", venue="backtest", price_precision=2, lot_size=1)`, a
`Subscription(instrument=..., datatype=Datatype.BARS, cadence="1h")`, a venue
id `"backtest"`, and overrides `decide` to exit positions whose risk hit then
buy on a fast/slow MA cross:

```python
from dataclasses import dataclass, field

from quant.data import Datatype, Subscription
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.strategies.base import ExitIntent, Strategy
from quant.utils.strategy_config import BaseStrategyConfig


@dataclass
class DemoMAConfig(BaseStrategyConfig):
    """Risk/execution fields + the declarative declarations for the strategy."""
    PRE_LOAD_DAYS: int = 60
    INITIAL_CAPITAL: float = 100_000.0
    MAX_CONCURRENT_POSITIONS: int = 1
    STOP_LOSS_PERCENT: float = 0.05
    TAKE_PROFIT_PERCENT: float = -1.0   # disabled sentinel
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 60 * 24 * 30
    MIN_SIGNAL_CONFIDENCE: float = 0.0
    BASE_SLIPPAGE_FACTOR: float = 0.001
    fast_window: int = 5
    slow_window: int = 20


def _instrument():
    return EquityInstrument(symbol="SPY", venue="backtest",
                            price_precision=2, lot_size=1)


def _subscription():
    return Subscription(instrument=_instrument(),
                        datatype=Datatype.BARS, cadence="1d")


class DemoMAStrategy(Strategy):
    name = "demo_ma"
    venue = "backtest"

    def __init__(self, config: DemoMAConfig | None = None) -> None:
        self.config = config or DemoMAConfig()
        self.instruments = [self.config.instruments or _instrument()]
        self.subscriptions = [self.config.subscriptions or _subscription()]
        super().__init__()   # validates the declared venue id

    def decide(self, events, portfolio) -> list:
        bars = events.bars("SPY")      # closed adjusted frame (Close series)
        if bars is None or bars.empty:
            return []
        close = bars["Close"]
        fast = close.rolling(self.config.fast_window).mean()
        slow = close.rolling(self.config.slow_window).mean()

        out: list = []
        # exits first: fold the manage/exits role into the same body.
        out += [
            ExitIntent(self.name, position=pos, reason="exit")
            for pos in portfolio.open_positions(self.name)
            if fast.iloc[-1] < slow.iloc[-1]
        ]
        # then entries.
        if fast.iloc[-1] > slow.iloc[-1]:
            from quant.portfolio import Side
            out.append(make_order(_instrument(), Side.BUY, 1, strategy=self.name))
        return out


# The one registry line → resolvable by name (and via an entry point, too).
STRATEGY_REGISTRY["demo_ma"] = DemoMAStrategy
```

The engine drives this in both environments: `process_strategy` resolves the
declared subscriptions, serves the due closed bars through `events.bars(...)`,
calls `decide(events, read_only_portfolio)`, and submits the returned
`Order`/`ExitIntent` items to the venue's execution client. For the full
runnable add-a-strategy recipe see `docs/extensibility.md`; the canonical shape
is `example_equity`.

You may shrink or drop the inline block and point at
`quant.strategies.example_equity` directly; the class + registry-line shape is
what the engine and registry depend on.

## Extension points

- **New strategy** — declare `config`/`name`/`instruments`/`subscriptions`/
  `venue` and override `decide(events, portfolio)`, then add one registry line
  (or an entry point under `quant.strategies`). Nothing else changes; bar
  delivery, venue submission, and position accounting already hold.
- **New data source** — implement `DataSourceProtocol` for
  `get_data(subscription, start, end)`; the engine stays deterministic as long
  as bars are adjusted + bar-driven (see `agents/data-access.md`).
- **New venue** — implement the `Venue` protocol / subclass `BaseVenue` and
  register it by name (see `agents/venue.md`).
- **Distribution/extras** — for a *new asset class*, the seam is a registered
  instrument + a venue execution client for that class; the `decide` authoring
  path itself is unchanged.

## Verify

- `uv run test` — the reference + add-a-strategy examples are part of the
  single suite.
- `uv run pytest quant/tests/backtest/test_golden_example_equity.py -q` — the
  reference strategy's golden replay stays green.