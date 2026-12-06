# Extensibility — recipes for the Qi extension surface

Qi is extended through protocol seams, not forks. Everything below runs against
the installed SDK. The convention for each recipe: **author (B)** replaces a
port (strategy / data source / venue / execution client) or builds on a
primitive (observability); the engine and the accounting spine stay untouched.

The listed `uv run python - <<'PY'` blocks are standalone and keyless (synthetic
bars, no AWS). Each has been run against this tree.

## 0. Shared setup

Recipes pull the offline bits straight from the library — synthetic bars from
`quant.data`, the reference config built directly, and a typed equity
instrument to subscribe with:

```python
from quant.data import Datatype, Subscription, SyntheticDataHandler
from quant.instruments import EquityInstrument
from quant.strategies.example_equity.strategy import ExampleEquityConfig
```

- `ExampleEquityConfig()` → a runnable SPY config on a declared 1h bars
  subscription with venue `"backtest"` (the reference `example_equity`).
- `SyntheticDataHandler(days=...)` → deterministic offline bars (implements
  `get_data(subscription, start, end)`, so it plugs straight into a venue /
  `Backtester`).

## 1. Add a strategy

A strategy is one class (a `Strategy` subclass with a single author body
`decide(events, portfolio)`) + one registry line. Nothing else changes. This is
the declarative authoring surface — see `agents/strategy-sdk.md` and the
reference `quant.strategies.example_equity` for the full picture.

```bash
uv run python - <<'PY'
from dataclasses import dataclass, field

from quant.data import Datatype, Subscription
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.portfolio import Side
from quant.strategies import STRATEGY_REGISTRY
from quant.strategies.base import ExitIntent, Strategy
from quant.utils.strategy_config import BaseStrategyConfig


def _instrument():
    return EquityInstrument(symbol="SPY", venue="backtest",
                            price_precision=2, lot_size=1)


@dataclass
class DemoConfig(BaseStrategyConfig):
    PRE_LOAD_DAYS: int = 60
    INITIAL_CAPITAL: float = 100_000.0
    MAX_CONCURRENT_POSITIONS: int = 1
    STOP_LOSS_PERCENT: float = 0.05
    TAKE_PROFIT_PERCENT: float = -1.0       # disabled sentinel
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 60 * 24 * 30
    MIN_SIGNAL_CONFIDENCE: float = 0.0
    BASE_SLIPPAGE_FACTOR: float = 0.001
    instruments: list = field(default_factory=lambda: [_instrument()])
    subscriptions: list = field(default_factory=lambda: [
        Subscription(instrument=_instrument(), datatype=Datatype.BARS, cadence="1d")
    ])
    venue: str = "backtest"


class MyStrategy(Strategy):
    name = "my_strategy"
    venue = "backtest"

    def __init__(self, config=None):
        self.config = config or DemoConfig()
        self.instruments = list(self.config.instruments)
        self.subscriptions = list(self.config.subscriptions)
        super().__init__()           # validates the declared venue id

    def decide(self, events, portfolio):
        bars = events.bars("SPY")    # closed adjusted daily Close series
        if bars is None or bars.empty:
            return []
        close = bars["Close"]
        out = []
        # exits first (the manage role folded into the same body), then entries.
        out += [
            ExitIntent(self.name, position=p, reason="exit")
            for p in portfolio.open_positions(self.name)
            if close.iloc[-1] < close.iloc[-2]
        ]
        if close.iloc[-1] > close.iloc[-2] and not portfolio.open_positions(self.name):
            out.append(make_order(_instrument(), Side.BUY, 1, strategy=self.name))
        return out


STRATEGY_REGISTRY["my_strategy"] = MyStrategy   # one registry line
PY
```

The engine drives this in both environments: `process_strategy` resolves the
declared subscriptions, serves the due closed bars, calls
`decide(events, read_only_portfolio)`, and submits the returned
`Order`/`ExitIntent` items to the venue's execution client. To ship a strategy
as a plugin **without SDK changes**, register it under the `quant.strategies`
entry-point group in your own distribution (see `agents/strategy-sdk.md`) — it
then resolves through `get_strategy(name)` with no fork.

## 2. Add a data source

Implement `DataSourceProtocol.get_data(subscription, start, end) -> DataFrame`
and attach it to a venue (a strategy's handler is the same seam). The engine
stays deterministic as long as bars are adjusted + bar-driven.

```bash
uv run python - <<'PY'
from quant.data import Datatype, Subscription, SyntheticDataHandler
from quant.instruments import EquityInstrument
from quant.venue.base import DataSourceProtocol

src = SyntheticDataHandler()
assert isinstance(src, DataSourceProtocol)   # runtime-checkable

sub = Subscription(
    instrument=EquityInstrument(symbol="SPY", venue="backtest",
                                price_precision=2, lot_size=1),
    datatype=Datatype.BARS, cadence="1d",
)
df = src.get_data(sub, "2024-01-02", "2024-01-10")
print("columns:", df.columns.tolist())       # Open/High/Low/Close/Volume
print("rows:", len(df))
PY
```

Weave it into a venue and an engine the same way the reference backtest does:
`Backtester(..., data_handler=your_source)` and attach it as a venue's
`data_source` — an `AlpacaDataHandler` (live) and `BacktestDataHandler`
(backtest, windowed pre-loaded frames) fulfill the same
`get_data(subscription, ...)` seam.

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

Execution is the one parity-sensitive seam. In backtest, fills are simulated by
the backtest venue's execution client (`BacktestExecutionClient` in
`quant/venue/backtest.py`) — the single fill engine the shared
`process_strategy` loop dispatches to. A custom execution flavor subclasses it
(or provides its own `submit(order) -> Fill | None`) and wires into a
`BacktestVenue`:

```bash
uv run python - <<'PY'
import logging

from quant.order import Order
from quant.strategies.example_equity.strategy import ExampleEquityConfig
from quant.venue import BacktestExecutionClient, BacktestVenue

cfg = ExampleEquityConfig()

class CustomClient(BacktestExecutionClient):
    """Custom fill logic over the typed-order seam."""
    def submit(self, order: Order):
        fill = super().submit(order)          # default simulated fill
        print("custom client saw:", order.side, order.quantity,
              fill.price if fill else None)
        return fill

client = CustomClient(config=cfg, ticker="SPY", logger=logging.getLogger("x"))
venue = BacktestVenue(execution_client=client)
print("venue id:", venue.id)                             # backtest
print("execution client:", type(venue.execution_client).__name__)  # CustomClient
PY
```

The same story holds live: reshape the live executor into the live venue's
execution client (`LiveExecutionClient`) and let the venue feed its fills into
a `Portfolio` (see `agents/portfolio.md`). Divergences between backtest and
live are then attributable only to the venue client.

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
| Strategy | `Strategy` (declarative `decide`) + one registry / entry-point line | `quant.strategies` |
| Data source | `DataSourceProtocol.get_data(subscription, ...)` | `quant.venue.base` |
| Venue | `Venue` / `BaseVenue`, registered by name | `quant.venue` |
| Execution client | `submit(order) -> Fill`; backtest fills simulated in `quant.venue.backtest`, live fills reconciled in `quant.venue.live` | `quant.venue` |
| Observability | `Span` + `Emitter` | `quant.observability` |
| Portfolio | fills-only state machine | `quant.portfolio` |
| Config | `ConfigSource` backend, registered by name | `quant.config` |

Each seam's invariants and extension points are detailed in its `agents/*.md`
doc — see the index in `AGENTS.md`.