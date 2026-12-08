# Extensibility — recipes for the Qi extension surface

Qi is extended through protocol seams, not forks. Everything below runs against
the installed SDK. The convention for each recipe: **author (B)** replaces a
port (strategy / data source / venue / executor) or builds on a primitive
(observability); the engine and the accounting spine stay untouched.

The listed `uv run python - <<'PY'` blocks are standalone and keyless (synthetic
bars, no AWS). Each has been run against this tree.

## 0. Shared setup

Recipes pull the offline bits straight from the library — synthetic bars from
`quant.data` and the reference config built directly:

```python
from quant.data import SyntheticDataHandler
from quant.strategies.example_equity.strategy import ExampleEquityConfig
```

- `ExampleEquityConfig()` → a runnable `example_equity` config (declarative
  surface: instruments / subscriptions / venue declared on the config).
- `SyntheticDataHandler(days=...)` → deterministic offline bars (implements
  the subscription-based `get_data(subscription, start, end)` seam, so it
  plugs straight into a `Backtester`).

## 1. Add a strategy

A strategy is one class (protocol) + one registry line. Nothing else changes.

```bash
uv run python - <<'PY'
from quant.backtest.backtester import Backtester
from quant.data import SyntheticDataHandler, Subscription, Datatype
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.strategies.base import Strategy
from quant.strategies.example_equity.strategy import ExampleEquityConfig
from quant.strategies import STRATEGY_REGISTRY

class MyStrategy(Strategy):
    name = "my_strategy"
    venue = "backtest"
    instruments = [EquityInstrument(symbol="SPY", venue="backtest")]
    subscriptions = [Subscription(instrument=instruments[0], datatype=Datatype.BARS, cadence="1d")]
    def __init__(self, config):
        self.config = config
        super().__init__()
    def decide(self, events, portfolio):
        # One author body: evaluate entries from the closed bars and the
        # injected read-only portfolio; return typed Order/ExitIntent items.
        bars = events.bars("SPY")
        if bars.empty:
            return []
        close = float(bars["Close"].iloc[-1])
        if not portfolio.open_positions(self.name):
            qty = 100.0  # fixed size for the recipe; size from contract facts in real strategies
            return [make_order(self.instruments[0], "BUY", qty, strategy=self.name)]
        return []

STRATEGY_REGISTRY["my_strategy"] = MyStrategy   # one registry line

cfg = ExampleEquityConfig()
bt = Backtester(cfg, MyStrategy(cfg), "2024-01-02", "2024-03-29", "SPY",
                data_handler=SyntheticDataHandler())
trades = bt.run_backtest()
print("trade-log rows:", len(trades))            # 1 (entered, held, forced close)
PY
```

To ship a strategy as a plugin **without SDK changes**, register it under the
`quant.strategies` entry-point group in your own distribution (see `agents/
strategy-sdk.md` and task 6.3) — it then resolves through `get_strategy(name)`
with no fork.

## 2. Add a data source

Implement the subscription-based `DataSourceProtocol` (`get_data(subscription,
start, end) -> DataFrame`) and hand it to the backtester (or a venue); the
engine stays deterministic as long as bars are adjusted + bar-driven.

```bash
uv run python - <<'PY'
from quant.venue.base import DataSourceProtocol
from quant.data import SyntheticDataHandler, Subscription
from quant.instruments import EquityInstrument

src = SyntheticDataHandler()
assert isinstance(src, DataSourceProtocol)   # runtime-checkable

sub = Subscription(EquityInstrument("SPY", venue="backtest"), Datatype.BARS, "1d")
df = src.get_data(sub, "2024-01-02", "2024-01-10")
print("columns:", df.columns.tolist())       # Open/High/Low/Close/Volume
print("rows:", len(df))
PY
```

Weave it into a venue and an engine the same way the reference backtest does:
`Backtester(..., data_handler=your_source)` and attach it as a venue's
`data_source`.

## 2b. Add a custom schedule (replaceable DetermineDue body)

Declare a pure scheduling rule on the strategy config's `node_bodies` map; the
engine wraps it into the pinned `DetermineDue` node contract. The rule is a pure
function of (declared subscriptions, now, venue calendar, last-delivered
state) — it may implement any uneven/non-calendar schedule but stays bar-driven
(no data fetches, no wall-clock reads):

```bash
uv run python - <<'PY'
from quant.core.engine import TradingEngine
from quant.utils.strategy_config import BaseStrategyConfig

class SessionMarks:
    """Due at every 30-minute mark (uneven, non-calendar schedule)."""
    def due(self, subscriptions, now, venue, last_delivered):
        del venue, last_delivered
        if now.minute % 30 == 0:
            return list(subscriptions)
        return []

strategy.config = BaseStrategyConfig(
    ..., node_bodies={"DetermineDue": SessionMarks()},
)
engine = TradingEngine(strategy, data_handler=...)
# GateBySession stays pinned — the venue session gate still bounds the run.
```

## 2c. Add a data adapter (non-subscription data seam)

Contribute data that is not bar-subscription shaped — a sentiment feed,
economic calendar, or account snapshot — to the typed `Events` surface via a
config-declared adapter (the ServeData→ShapeEvents seam):

```python
class SentimentAdapter:
    def adapt(self, events, portfolio) -> dict[str, pd.DataFrame]:
        del events, portfolio
        return {"sentiment": frame}   # readable via events.data("sentiment")

strategy.config = BaseStrategyConfig(..., data_adapters=[SentimentAdapter()])
```

The same adapter body runs backtest and live and replays identically (it is a
pure body of its node inputs).

## 3. Add a venue

Subclass `BaseVenue` (or implement the `Venue` protocol), register it by name,
and resolve it the same way the built-in `alpaca` / `backtest` venues are.

```bash
uv run python - <<'PY'
from datetime import datetime, time
from quant.venue import BaseVenue, register_venue, venue_by_name

class CryptoVenue(BaseVenue):
    id = "crypto"
    def __init__(self, **kw):
        # The forced close is derived as (close - buffer); 15 minutes before
        # the 17:00 close is 16:45, matching the close-time forced exit.
        super().__init__(**kw,
                         default_open=time(9, 0), default_close=time(17, 0),
                         force_close_before_minutes=15,
                         treat_no_calendar_as_closed=False)

register_venue("crypto", CryptoVenue)
cv = venue_by_name("crypto")
print("open at 12:00:", cv.is_open_at(datetime(2024, 6, 3, 12, 0)))   # True
print("open at 06:00:", cv.is_open_at(datetime(2024, 6, 3, 6, 0)))    # False
PY
```

## 4. Extend the execution seam (venue execution client)

Execution is the one parity-sensitive seam. In backtest, fills are simulated
by the backtest venue's execution client (`BacktestExecutionClient` in
`quant/venue/backtest.py`) — the single fill engine the shared
`process_strategy` loop dispatches to. A custom execution flavor subclasses
it (or provides its own `submit(order) -> Fill | None`) and wires into a
`BacktestVenue`:

```bash
uv run python - <<'PY'
import logging

import pandas as pd

from quant.order import Order
from quant.strategies.example_equity.strategy import ExampleEquityConfig
from quant.venue import BacktestExecutionClient, BacktestVenue

cfg = ExampleEquityConfig(INTERVAL="1d", MANAGE_INTERVAL="1d")

class CustomClient(BacktestExecutionClient):
    """Custom fill logic over the typed-order seam."""
    def submit(self, order: Order):
        fill = super().submit(order)          # default simulated fill
        print("custom client saw:", order.side, order.quantity,
              fill.price if fill else None)
        return fill

client = CustomClient(config=cfg, ticker="SPY",
                      logger=logging.getLogger("x"),
                      df_signals=pd.DataFrame(), df_manage=pd.DataFrame())
venue = BacktestVenue(execution_client=client)
print("venue id:", venue.id)                             # backtest
print("execution client:", type(venue.execution_client).__name__)  # CustomClient
PY
```

The same story holds live: reshape the live executor into the live venue's
execution client and let the venue feed its fills into a `Portfolio` (see
`agents/portfolio.md`). Divergences between backtest and live are then
attributable only to the venue client.

## 5. Build on observability

Observability is spans + an emitter. An extended monitor is just a sink.

```bash
uv run python - <<'PY'
from quant.observability import Emitter, Span, SpanName

class HeartbeatEmitter(Emitter):
    def __init__(self):
        self.rows = []
    def emit(self, event):
        if event.get("kind") == "heartbeat":
            self.rows.append(event)

hb = HeartbeatEmitter()
hb.emit({"kind": "heartbeat", "main_loop_lag_ns": 1234})
hb.emit({"kind": "decision", "x": 1})          # not a heartbeat -> ignored

# the same Span primitive the trader uses, pointed at your sink:
with Span(SpanName.MAIN_LOOP_LAG, emit=hb.emit):
    pass

print("heartbeats:", len(hb.rows))             # 1
PY
```

`SpanName` is the closed key set — producers and consumers share it, so your
monitor reads the exact rows backtest and live produce (age ∥ duration kept
distinct). No engine modification needed.

## Where each seam lives

| Seam | Contract | Reference |
|---|---|---|
| Strategy | `StrategyProtocol` + one registry / entry-point line | `quant.strategies` |
| Data source | `DataSourceProtocol` | `quant.venue.base` |
| Venue | `Venue` / `BaseVenue`, registered by name | `quant.venue` |
| Execution client | `submit(order) -> Fill`; backtest fills simulated in `quant.venue.backtest`, live fills reconciled in `quant.venue.live` | `quant.venue` |
| Observability | `Span` + `Emitter` | `quant.observability` |
| Portfolio | fills-only state machine | `quant.portfolio` |
| Config | `ConfigSource` backend, registered by name | `quant.config` |

Each seam's invariants and extension points are detailed in its `agents/*.md`
doc — see the index in `AGENTS.md`.