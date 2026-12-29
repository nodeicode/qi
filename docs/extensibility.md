# Extensibility — recipes for the Qi extension surface

Qi is extended through seams, not forks. Everything below runs against the
installed SDK. The convention for each recipe: **author (B)** replaces a seam
(strategy / data handler / venue / execution client) or builds on a primitive
(observability); the decision pipeline and the accounting spine stay untouched.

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
  surface: instruments + venue declared on the config).
- `SyntheticDataHandler(days=...)` → deterministic offline bars (a concrete
  handler with `kinds = ("bars",)` and the shipped
  `get_data(instrument, kind, cadence, start, end)` read, so it plugs straight
  into a `Backtester` as its `data_handler`).

## 1. Add a strategy

A strategy is one class (``StrategyBase``: ``fetch`` + ``decide``) + one
registry line. It owns the handlers it reads: the bar handler lands on
``self.bars`` through its constructor, and the backtester constructs the
strategy with its per-run replay handler through ``strategy_build``.

```bash
uv run python - <<'PY'
import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.data import SyntheticDataHandler
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.strategies import STRATEGY_REGISTRY
from quant.strategies.example_equity.strategy import ExampleEquityConfig

class MyStrategy(StrategyBase):
    name = "my_strategy"
    venue = "backtest"
    instruments = [EquityInstrument(symbol="SPY", venue="backtest")]

    def __init__(self, config, bars=None):
        super().__init__(config)
        self.bars = bars            # this strategy's own handler attribute

    async def fetch(self, venue, *, stop=None, run_start=None):
        # Data entry: read the served bar index from the bound handler, then
        # pull a trailing window per bar-open stamp and yield one Delivered
        # frame per decision. venue is for the session gate / fills only — it
        # serves no data. The handler trims every read to the bars it holds.
        source = self.bars
        if source is None:
            raise RuntimeError(
                f"strategy {self.name!r} reads daily bars but no handler is bound"
            )
        instrument = self.instruments[0]
        grid = source.get_data(
            instrument, "bars", "1d",
            pd.Timestamp("2000-01-01"), pd.Timestamp("2030-12-31"),
        )
        if grid is None or grid.empty:
            return
        at_least = pd.Timestamp(run_start) if run_start is not None else grid.index.min()
        for ts in grid.sort_index().index:
            if ts < at_least:
                continue
            window = source.get_data(
                instrument, "bars", "1d", ts - pd.Timedelta(days=5), ts
            )
            yield Delivered(window, ts, "1d")

    def decide(self, data, portfolio):
        # One author body: evaluate entries and exits from the delivered
        # window and the injected read-only portfolio; return typed Orders.
        if data.empty:
            return []
        if not portfolio.open_positions(self.name):
            qty = 100.0  # fixed size for the recipe; size from contract facts in real strategies
            return [make_order(self.instruments[0], "BUY", qty, strategy=self.name)]
        return []

STRATEGY_REGISTRY["my_strategy"] = MyStrategy   # one registry line

cfg = ExampleEquityConfig()
bt = Backtester(
    cfg, None, "2024-01-02", "2024-03-29", "SPY",
    data_handler=SyntheticDataHandler(),
    strategy_build=lambda env: MyStrategy(env.config, bars=env.handlers["bars"]),
)
trades = bt.run_backtest()
print("trade-log rows:", len(trades))            # 1 — entered at the first bar
PY
```

The backtester builds the run's replay handler over `data_handler` and
constructs the strategy with it before the run, so the strategy reads its window
exactly the way a live strategy reads its broker-backed handler.

To ship a strategy as a plugin **without SDK changes**, register it under the
`quant.strategies` entry-point group in your own distribution (see
`agents/strategy-sdk.md`) — it then resolves through `get_strategy(name)`
with no fork.

## 2. Add a data handler

A handler is a concrete object: a `kinds` tuple saying which series it answers
and a `get_data(instrument, kind, cadence, start, end, *, use_cache=True)`
returning the canonical bar frame. There is no protocol to implement and no base
class to inherit — a strategy reads it from its own attribute, and the handler
stays deterministic as long as its bars are adjusted and freed of still-forming
bars.

```bash
uv run python - <<'PY'
import pandas as pd

from quant.data import BARS_COLUMNS, SyntheticDataHandler

src = SyntheticDataHandler()
print("kinds:", src.kinds)                   # ('bars',)

instrument = type("I", (), {"symbol": "SPY", "venue": "backtest"})()
df = src.get_data(instrument, "bars", "1d", "2024-01-02", "2024-01-10")
print("columns:", df.columns.tolist())       # Open/High/Low/Close/Volume
print("canonical:", tuple(df.columns) == BARS_COLUMNS)   # True
print("rows:", len(df))
PY
```

Feed a handler of your own to the same runner the reference backtest uses:
`Backtester(..., data_handler=your_handler)` — the backtester wraps it in a
per-run replay handler (lazy load, resident frame, `searchsorted` windows) and
binds that to the strategy.

## 2b. Add a custom schedule (own the cadence in `fetch`)

There is no scheduling node to replace: the `fetch` generator the strategy
writes **is** the schedule. It walks the bar index its handler serves and yields
one `Delivered` frame at whatever instants it chooses — uneven, weekly, or
non-calendar cadences are all just loop conditions. Producers still own timing
(no wall-clock reads, no polling), and the venue session gate still bounds the
run:

```bash
uv run python - <<'PY'
import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.data import SyntheticDataHandler
from quant.instruments import EquityInstrument
from quant.strategies.example_equity.strategy import ExampleEquityConfig

class ThrottledStrategy(StrategyBase):
    """One decision every three closed bars — an uneven, non-calendar cadence."""

    name = "throttled"
    venue = "backtest"
    instruments = [EquityInstrument(symbol="SPY", venue="backtest")]

    def __init__(self, config, *, bars=None):
        super().__init__(config)
        self.bars = bars

    async def fetch(self, venue, *, stop=None, run_start=None):
        instrument = self.instruments[0]
        grid = self.bars.get_data(
            instrument, "bars", "1d",
            pd.Timestamp("2000-01-01"), pd.Timestamp("2030-12-31"),
        )
        if grid is None or grid.empty:
            return
        at_least = pd.Timestamp(run_start) if run_start is not None else grid.index.min()
        seen = 0
        for ts in grid.sort_index().index:
            if ts < at_least:
                continue
            seen += 1
            if seen % 3 != 0:
                continue                 # one decision per three closed bars
            window = self.bars.get_data(
                instrument, "bars", "1d", ts - pd.Timedelta(days=10), ts
            )
            yield Delivered(window, ts, "1d")

    def decide(self, data, portfolio):
        return []                        # the recipe is about the schedule, not the trades

cfg = ExampleEquityConfig()
bt = Backtester(
    cfg, None, "2024-01-02", "2024-03-29", "SPY",
    data_handler=SyntheticDataHandler(),
    strategy_build=lambda env: ThrottledStrategy(
        env.config, bars=env.handlers["bars"]
    ),
)
bt.run_backtest()
print("decisions over the window:", len(bt.strategy.records))   # 21
PY
```

## 2c. Add a custom frame (non-bar data through `fetch`)

Non-bar data — a sentiment feed, an economic calendar, an account snapshot —
rides the same seam: ``fetch`` shapes the payloads and delivers them in the one
``Delivered`` frame ``decide`` reads, so the same frame shape runs backtest and
live identically:

```bash
uv run python - <<'PY'
import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.data import SyntheticDataHandler
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.strategies.example_equity.strategy import ExampleEquityConfig

class SentimentStrategy(StrategyBase):
    """Delivers bars plus a hand-built sentiment value per decision."""

    name = "sentiment"
    venue = "backtest"
    instruments = [EquityInstrument(symbol="SPY", venue="backtest")]

    def __init__(self, config, *, bars=None):
        super().__init__(config)
        self.bars = bars

    async def fetch(self, venue, *, stop=None, run_start=None):
        instrument = self.instruments[0]
        grid = self.bars.get_data(
            instrument, "bars", "1d",
            pd.Timestamp("2000-01-01"), pd.Timestamp("2030-12-31"),
        )
        if grid is None or grid.empty:
            return
        at_least = pd.Timestamp(run_start) if run_start is not None else grid.index.min()
        for ts in grid.sort_index().index:
            if ts < at_least:
                continue
            bars = self.bars.get_data(
                instrument, "bars", "1d", ts - pd.Timedelta(days=10), ts
            )
            # A non-bar payload shaped by the author, delivered next to the bars.
            sentiment = (
                float(bars["Close"].mean() / bars["Close"].iloc[0])
                if len(bars) > 1 else 1.0
            )
            yield Delivered({"bars": bars, "sentiment": sentiment}, ts, "1d")

    def decide(self, data, portfolio):
        if data["bars"].empty:
            return []
        if data["sentiment"] >= 1.02 and not portfolio.open_positions(self.name):
            return [make_order(self.instruments[0], "BUY", 1.0, strategy=self.name)]
        return []

cfg = ExampleEquityConfig()
bt = Backtester(
    cfg, None, "2024-01-02", "2024-03-29", "SPY",
    data_handler=SyntheticDataHandler(),
    strategy_build=lambda env: SentimentStrategy(
        env.config, bars=env.handlers["bars"]
    ),
)
trades = bt.run_backtest()
print("sentiment-gated entries:", len(trades))                 # 1
PY
```

## 3. Add a venue

Subclass `BaseVenue` (or implement the `Venue` protocol), register it by name,
and resolve it the same way the built-in `alpaca` / `backtest` venues are. A
venue owns identity, session, account access and execution — never data:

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
print("serves data:", hasattr(cv, "data_source"))                     # False
PY
```

A strategy's `fetch` reads the handler its host bound onto it — a live venue
never supplies bars.

## 4. Extend the execution seam (venue execution client)

Execution is the one parity-sensitive seam. In backtest, fills are simulated
by the backtest venue's execution client (`BacktestExecutionClient` in
`quant/venue/backtest.py`) — the single fill engine `StrategyBase.run`'s
submit path dispatches to. A custom execution flavor subclasses it (or provides
its own `submit(order, *, now=None, cadence=None) -> Fill | None`) and wires it
into a `BacktestVenue`:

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
    def submit(self, order, *, now=None, cadence=None, reference_price=None):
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
distinct). No pipeline modification needed.

## Where each seam lives

| Seam | Contract | Reference |
|---|---|---|
| Strategy | `StrategyBase` (`fetch`/`decide`/`run`) + one registry / entry-point line | `quant.core` |
| Data handler | a concrete object with `kinds` + `get_data(instrument, kind, cadence, start, end)`; owned by the strategy that reads it | `quant.data` |
| Venue | `Venue` / `BaseVenue`, registered by name; session + account + execution, no data | `quant.venue` |
| Execution client | `submit(order, now=…, cadence=…) -> Fill`; backtest fills simulated in `quant.venue.backtest`, live fills reconciled in `quant.venue.live` | `quant.venue` |
| Observability | `Span` + `Emitter` | `quant.observability` |
| Portfolio | fills-only state machine | `quant.portfolio` |
| Config | `ConfigSource` backend, registered by name | `quant.config` |

Each seam's invariants and extension points are detailed in its `agents/*.md`
doc — see the index in `AGENTS.md`.
