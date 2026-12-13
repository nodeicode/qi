# Extensibility — recipes for the Qi extension surface

Qi is extended through protocol seams, not forks. Everything below runs against
the installed SDK. The convention for each recipe: **author (B)** replaces a
port (strategy / data source / venue / execution client) or builds on a primitive
(observability); the strategy-run pipeline and the accounting spine stay
untouched.

The listed `uv run python - <<'PY'` blocks are standalone and keyless (synthetic
bars, no AWS). Each has been run against this tree.

## 0. Shared setup

Recipes pull the offline bits straight from the library — synthetic bars from
`quant.data` and the reference strategy directly:

```python
from quant.data import Feed, SyntheticDataHandler
from quant.strategies.example_equity.strategy import ExampleEquityConfig
```

- `ExampleEquityConfig()` → a runnable `example_equity` config (declarative
  surface: instruments / feeds / venue declared on the config).
- `SyntheticDataHandler(days=...)` → deterministic offline business-day bars.
  It serves the feed-keyed `get_data(feed, start, end)` seam, so pair it with a
  matching feed cadence (`1d`) in the recipes below.
- `Feed(symbol, venue, datatype="bars", cadence)` → the stable data identity
  every handler fulfills.

## 1. Add a strategy

A strategy is one class (fetch/decide/run) + one registry line. Nothing else
changes. `fetch` publishes the settled frames at the strategy's own cadence;
`decide` is the single author body:

```bash
uv run python - <<'PY'
import pandas as pd

from quant.backtest.backtester import Backtester
from quant.data import SyntheticDataHandler, Feed
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.strategies.base import Strategy
from quant.strategies.example_equity.strategy import ExampleEquityConfig
from quant.strategies import STRATEGY_REGISTRY

class MyStrategy(Strategy):
    name = "my_strategy"
    venue = "backtest"
    instruments = [EquityInstrument(symbol="SPY", venue="backtest")]
    feeds = [Feed(symbol="SPY", venue="backtest", cadence="1d")]
    def __init__(self, config):
        self.config = config
        super().__init__()
    def fetch(self, now, venue):
        # Cadence is strategy-owned: publish the just-closed window of each
        # declared feed when its bar boundary advanced, then record the
        # boundary only after the publish succeeded (a failed read is
        # re-offered on the next fetch).
        for feed in self.feeds:
            boundary = self.next_closed(feed, now)
            if boundary is None:
                continue
            start = boundary - pd.Timedelta(days=120)
            window = venue.data_source.get_data(feed, start, boundary)
            self.publish(feed, window, now=now)
            self.advance_closed(feed, boundary)
    def decide(self, data, portfolio):
        # One author body: evaluate entries and exits from the published frame
        # and the injected read-only portfolio; return typed Order items.
        bars = data if isinstance(data, pd.DataFrame) else pd.DataFrame()
        if bars.empty:
            return []
        close = float(bars["Close"].iloc[-1])
        if not portfolio.open_positions(self.name):
            qty = 100.0  # fixed size for the recipe; size from contract facts in real strategies
            return [make_order(self.instruments[0], "BUY", qty, strategy=self.name)]
        return []

STRATEGY_REGISTRY["my_strategy"] = MyStrategy   # one registry line

cfg = ExampleEquityConfig(feeds=[Feed(symbol="SPY", venue="backtest", cadence="1d")])
bt = Backtester(cfg, MyStrategy(cfg), "2024-01-02", "2024-03-29", "SPY",
                data_handler=SyntheticDataHandler())
trades = bt.run_backtest()
print("trade-log rows:", len(trades))            # 1 (entered, held, forced close)
PY
```

To ship a strategy as a plugin **without SDK changes**, register it under the
`quant.strategies` entry-point group in your own distribution (see
`agents/strategy-sdk.md`) — it then resolves through `get_strategy(name)`
with no fork.

## 2. Add a data source

Implement the feed-keyed `DataSourceProtocol` (`get_data(feed, start, end) ->
DataFrame`) and hand it to the backtester (or a venue); the strategy-run path
stays deterministic as long as bars are adjusted.

```bash
uv run python - <<'PY'
from quant.venue.base import DataSourceProtocol
from quant.data import SyntheticDataHandler, Feed

src = SyntheticDataHandler()
assert isinstance(src, DataSourceProtocol)   # runtime-checkable

feed = Feed(symbol="SPY", venue="backtest", cadence="1d")
df = src.get_data(feed, "2024-01-02", "2024-01-10")
print("columns:", df.columns.tolist())       # Open/High/Low/Close/Volume
print("rows:", len(df))
PY
```

Weave it into a venue the same way the reference backtest does:
`Backtester(..., data_handler=your_source)` and attach it as a venue's
`data_source`, so the strategy's `fetch` reads bars through the venue.

## 2b. Own the cadence (strategy-owned scheduling)

The deleted engine-node scheduling seam is gone: cadence now lives entirely in
the strategy's `fetch`. Bar alignment (`next_closed` / `closed_bar_asof`) is one
option; any schedule the strategy chooses (time-of-day marks, events, an
account snapshot) is expressible there. The venue session calendar remains the
pinned gate — a strategy cannot schedule around a closed market. Non-bar data
shapes (a sentiment feed, an economic calendar) are published through the same
`fetch` and consumed by `decide`; there is no separate adapter/node.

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
`quant/venue/backtest.py`) — the fill engine the strategy-owned run loop
dispatches to with the delivery clock + feed cadence. A custom execution
flavor subclasses it (or provides its own `submit(order, *, now=..., cadence=...)`)
and wires into a `BacktestVenue`:

```bash
uv run python - <<'PY'
import logging

import pandas as pd

from quant.order import Order
from quant.strategies.example_equity.strategy import ExampleEquityConfig
from quant.venue import BacktestExecutionClient, BacktestVenue

cfg = ExampleEquityConfig()

class CustomClient(BacktestExecutionClient):
    """Custom fill logic over the typed-order seam."""
    def submit(self, order: Order, *, now=None, cadence=None):
        fill = super().submit(order, now=now, cadence=cadence)
        print("custom client saw:", order.side, order.quantity,
              fill.price if fill else None)
        return fill

client = CustomClient(
    config=cfg, ticker="SPY",
    logger=logging.getLogger("x"), df_manage=pd.DataFrame(),
)
venue = BacktestVenue(execution_client=client)
print("venue id:", venue.id)                             # backtest
print("execution client:", type(venue.execution_client).__name__)  # CustomClient
PY
```

The same story holds live: the live venue's execution client
(`LiveExecutionClient`) is where orders land, and its fills feed a `Portfolio`
(see `agents/portfolio.md`). Divergences between backtest and live are then
attributable only to the venue client.

## 5. Build on observability

Observability is spans + an emitter. An extended monitor is just a sink. The
run path emits `FETCH` / `DECIDE` / `DECISION_SUBMIT` duration spans; the
trader emits per-strategy cadence-lag / store-bounds heartbeat series.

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
hb.emit({"kind": "heartbeat", "strategy": "example_equity", "cadence_lag_ns": 12})
hb.emit({"kind": "decision", "x": 1})          # not a heartbeat -> ignored

# the same Span primitive the run path uses, pointed at your sink:
with Span(SpanName.FETCH, emit=hb.emit):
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
| Strategy | `StrategyBase` (fetch/decide/run) + one registry / entry-point line | `quant.core.strategy` / `quant.strategies` |
| Data source | `DataSourceProtocol` (`get_data(feed, start, end)`) | `quant.venue.base` |
| Venue | `Venue` / `BaseVenue`, registered by name | `quant.venue` |
| Execution client | `submit(order, *, now=..., cadence=...) -> Fill`; backtest fills simulated in `quant.venue.backtest`, live fills reconciled in `quant.venue.live` | `quant.venue` |
| Observability | `Span` + `Emitter` | `quant.observability` |
| Portfolio | fills-only state machine | `quant.portfolio` |
| Config | `ConfigSource` backend, registered by name | `quant.config` |

Each seam's invariants and extension points are detailed in its `agents/*.md`
doc — see the index in `AGENTS.md`.
