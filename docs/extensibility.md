# Extensibility — recipes for the Qi extension surface

Qi is extended through concrete seams, not forks. Everything below runs against
the installed SDK. The convention for each recipe: **author (B)** replaces a
seam (strategy / data handler / venue / execution client) or builds on a
primitive (observability); the decision pipeline and the accounting spine stay
untouched.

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
  surface: `instruments` / `venue` on the config; cadence is named per call in
  the strategy's `fetch`, not declared on the config).
- `SyntheticDataHandler(days=...)` → deterministic offline bars. It offers
  `get_data` (a research window) and `feed` (one `(frame, stamp)` item per
  settled bar), so it plugs straight into a `Backtester`.

## 1. Add a strategy

A strategy is one class (``StrategyBase``: ``fetch`` + ``decide``) + one
registry line. Nothing else changes.

```bash
uv run python - <<'PY'
import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.data import SyntheticDataHandler
from quant.order import make_order
from quant.strategies import STRATEGY_REGISTRY
from quant.strategies.example_equity.strategy import ExampleEquityConfig

class MyStrategy(StrategyBase):
    name = "my_strategy"
    venue = "backtest"

    def __init__(self, config, *, data=None):
        # The base owns self.config and validates the config type + venue id;
        # ``data`` is the handler the host injects before the run.
        super().__init__(config, data=data)

    async def fetch(self, venue, *, stop=None, run_start=None):
        # Data entry: await the injected handler's feed and type each item
        # into a Delivered. The handler owns waiting and the closed-bar slice;
        # this generator holds no state and reads no clock.
        instrument = self.config.instruments[0]
        async for frame, stamp in self.data.feed(
            instrument, "bars", "1d",
            lookback=pd.Timedelta(days=10),
            since=run_start,
        ):
            yield Delivered(frame, stamp, "1d")

    def decide(self, data, portfolio):
        # One author body: entries and exits from the delivered frame plus the
        # injected read-only portfolio; return typed Orders only.
        if data.empty:
            return []
        instrument = self.config.instruments[0]
        if not portfolio.open_positions(self.name):
            qty = 100.0  # fixed size for the recipe; size from contract facts in real strategies
            return [make_order(instrument, "BUY", qty, strategy=self.name)]
        return []

STRATEGY_REGISTRY["my_strategy"] = MyStrategy   # one registry line

cfg = ExampleEquityConfig()
bt = Backtester(
    cfg, MyStrategy(cfg), "2024-01-02", "2024-03-29", "SPY",
    data_handler=SyntheticDataHandler(),
)
trades = bt.run_backtest()
print("trade-log rows:", len(trades))            # 1 — entered at the first bar
PY
```

The backtester injects its replay handler onto `strategy.data`; the live trader
injects the broker-backed handler. The strategy never learns which one it got.

To ship a strategy as a plugin **without SDK changes**, register it under the
`quant.strategies` entry-point group in your own distribution (see
`agents/strategy-sdk.md`) — it then resolves through `get_strategy(name)`
with no fork.

## 2. Add a data handler

There is no shared data protocol to implement: write a concrete handler with
the two surfaces the rest of the SDK calls — `get_data(instrument, kind,
cadence, start, end, *, use_cache=True)` for research windows and
`feed(instrument, kind, cadence, *, lookback=None, since=None)` for decision
items — declare the `kinds` you answer, and raise on a kind you do not. A
handler that only answers `get_data` still backs a backtest: the backtester's
replay handler loads through it and serves the feed from the resident frame.

```bash
uv run python - <<'PY'
import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.data import validate_bars
from quant.strategies.example_equity.strategy import ExampleEquityConfig

class ParquetBars:
    """A concrete handler over a frame the caller already holds."""

    kinds = ("bars",)

    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame.sort_index()

    def get_data(self, instrument, kind, cadence, start, end, *, use_cache=True):
        if kind not in self.kinds:
            raise ValueError(f"ParquetBars serves {self.kinds}, got {kind!r}")
        s, e = pd.Timestamp(start), pd.Timestamp(end)
        window = self._frame.loc[(self._frame.index >= s) & (self._frame.index <= e)]
        # Canonical shape: the SDK's validator enforces the bar columns and index.
        return validate_bars(window) if not window.empty else window

idx = pd.date_range("2023-06-01", periods=40, freq="B")
frame = pd.DataFrame(
    {"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.5, "Volume": 1000.0},
    index=idx,
)
source = ParquetBars(frame)
print("columns:", list(source.get_data(None, "bars", "1d", "2023-06-01", "2023-06-10").columns))

class BuyAndHold(StrategyBase):
    name = "buy_and_hold"
    venue = "backtest"

    def __init__(self, config, *, data=None):
        super().__init__(config, data=data)

    async def fetch(self, venue, *, stop=None, run_start=None):
        instrument = self.config.instruments[0]
        async for bars, stamp in self.data.feed(
            instrument, "bars", "1d", since=run_start
        ):
            yield Delivered(bars, stamp, "1d")

    def decide(self, data, portfolio):
        return []

cfg = ExampleEquityConfig()
bt = Backtester(cfg, BuyAndHold(cfg), "2023-06-30", "2023-07-28", "SPY",
                data_handler=source)
bt.run_backtest()
print("dispatched frames:", len(bt.strategy.records))   # 19
PY
```

For a live-shaped handler, implement `feed` as an async generator over your own
settled series, yielding one `(frame, stamp)` per bar with the frame ending at
the last bar closed as of that bar's open stamp — the same rule the shipped
handlers use, which is what keeps a recorded run a preview of the live one.
Register the handler by name (`register_datasource`, or the
`quant.datasources` entry-point group) to select it from config.

## 2b. Add a custom schedule (own the cadence in `fetch`)

There is no scheduling node to replace: the `fetch` generator the strategy
writes **is** the schedule. It awaits the handler's feed and yields a frame at
whatever instants it chooses — uneven, weekly, or non-calendar cadences are all
just loop conditions. The handler still owns waiting and the closed-bar slice,
the author body still reads no clock, and the venue session gate still bounds
the run:

```bash
uv run python - <<'PY'
import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.data import SyntheticDataHandler
from quant.strategies.example_equity.strategy import ExampleEquityConfig

class ThrottledStrategy(StrategyBase):
    """One decision every three settled bars — an uneven, non-calendar cadence."""

    name = "throttled"
    venue = "backtest"

    def __init__(self, config, *, data=None):
        super().__init__(config, data=data)

    async def fetch(self, venue, *, stop=None, run_start=None):
        instrument = self.config.instruments[0]
        seen = 0
        async for frame, stamp in self.data.feed(
            instrument, "bars", "1d",
            lookback=pd.Timedelta(days=10),
            since=run_start,
        ):
            seen += 1
            if seen % 3:
                continue                 # one decision per three settled bars
            yield Delivered(frame, stamp, "1d")

    def decide(self, data, portfolio):
        return []                        # the recipe is about the schedule, not the trades

cfg = ExampleEquityConfig()
bt = Backtester(
    cfg, ThrottledStrategy(cfg), "2024-01-02", "2024-03-29", "SPY",
    data_handler=SyntheticDataHandler(),
)
bt.run_backtest()
print("decisions over the window:", len(bt.strategy.records))  # 21
PY
```

## 2c. Add a custom frame (non-bar data through `fetch`)

Non-bar data — a sentiment feed, an economic calendar, an account snapshot —
rides the same seam: ``fetch`` shapes the payloads and wraps bars plus extras
in the one ``Delivered`` frame ``decide`` reads. The same frame shape runs
backtest and live identically:

```bash
uv run python - <<'PY'
import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.data import SyntheticDataHandler
from quant.order import make_order
from quant.strategies.example_equity.strategy import ExampleEquityConfig

class SentimentStrategy(StrategyBase):
    """Delivers bars plus a hand-built sentiment value per decision."""

    name = "sentiment"
    venue = "backtest"

    def __init__(self, config, *, data=None):
        super().__init__(config, data=data)

    async def fetch(self, venue, *, stop=None, run_start=None):
        instrument = self.config.instruments[0]
        async for bars, stamp in self.data.feed(
            instrument, "bars", "1d",
            lookback=pd.Timedelta(days=10),
            since=run_start,
        ):
            # A non-bar payload shaped by the author, delivered next to the bars.
            sentiment = (
                float(bars["Close"].mean() / bars["Close"].iloc[0])
                if len(bars) > 1 else 1.0
            )
            yield Delivered({"bars": bars, "sentiment": sentiment}, stamp, "1d")

    def decide(self, data, portfolio):
        if data["bars"].empty:
            return []
        if data["sentiment"] >= 1.02 and not portfolio.open_positions(self.name):
            return [make_order(self.config.instruments[0], "BUY", 1.0, strategy=self.name)]
        return []

cfg = ExampleEquityConfig()
bt = Backtester(
    cfg, SentimentStrategy(cfg), "2024-01-02", "2024-03-29", "SPY",
    data_handler=SyntheticDataHandler(),
)
trades = bt.run_backtest()
print("sentiment-gated entries:", len(trades))   # 1
PY
```

## 3. Add a venue

Subclass `BaseVenue` (or implement the `Venue` protocol), register it by name,
and resolve it the same way the built-in `alpaca` / `backtest` venues are. A
venue carries identity, session, account access, and an execution client — it
never serves data.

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
`quant/venue/backtest.py`) — the single fill engine `StrategyBase.run`'s
submit path dispatches to. A custom execution flavor subclasses
it (or provides its own `submit(order, *, now=None, cadence=None)` returning
`Fill | None`) and wires into a `BacktestVenue`:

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
    def submit(self, order: Order, *, now=None, cadence=None, reference_price=None):
        fill = super().submit(order, now=now, cadence=cadence,
                              reference_price=reference_price)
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
| Data handler | concrete `feed` + `get_data` (no shared protocol) | `quant.data` |
| Venue | `Venue` / `BaseVenue`, registered by name, no data surface | `quant.venue` |
| Execution client | `submit(order, *, now=None, cadence=None) -> Fill \| None`; backtest fills simulated in `quant.venue.backtest`, live fills reconciled in `quant.venue.live` | `quant.venue` |
| Observability | `Span` + `Emitter` | `quant.observability` |
| Portfolio | fills-only state machine | `quant.portfolio` |
| Config | `ConfigSource` backend, registered by name | `quant.config` |

Each seam's invariants and extension points are detailed in its `agents/*.md`
doc — see the index in `AGENTS.md`.
