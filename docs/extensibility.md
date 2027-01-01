# Extensibility — recipes for the Qi extension surface

Qi is extended through seams, not forks. Everything below runs against the
installed SDK. The convention for each recipe: **author (B)** replaces a seam
(strategy / data handler / venue / execution client) or builds on a primitive
(observability); the decision pipeline and the accounting spine stay untouched.

The listed `uv run python - <<'PY'` blocks are standalone and keyless (synthetic
bars, no AWS). Each one was executed against this tree, and the `print` output
shown is what it printed. Run them from the repo root with `quant/src` on the
path (inside this repo: `PYTHONPATH=quant/src .venv/bin/python -`).

## 0. Shared setup

Recipes pull the offline bits straight from the library — synthetic bars from
`quant.data` and the reference strategy's own config dataclass:

```python
from quant.data import SyntheticDataHandler
from quant.strategies.example_equity.strategy import ExampleEquityConfig
```

- `ExampleEquityConfig()` → `example_equity`'s **own** config object. A strategy
  owns its config: the class lives in the strategy's package, `StrategyBase`
  stores it and reads no field of it, so there is no base config class to
  subclass and no schema the SDK can grow a dependency on.
- `SyntheticDataHandler(days=...)` → deterministic offline bars (a concrete
  handler with `kinds = ("bars",)` and the shipped
  `get_data(instrument, kind, cadence, start, end)` read, so it plugs straight
  into a `Backtester` as its `data_handler`).

## 1. Add a strategy

A strategy is one class (`StrategyBase`: `fetch` + `decide`) + one registry
line. It owns the handlers it reads — the bar handler lands on `self.bars`
through its constructor — and it declares the venue its orders route on, as a
constructor argument or a class attribute that the base validates against the
venue registry. It owns its config object too; the backtester constructs the
strategy with its per-run replay handler through `strategy_build`.

```bash
uv run python - <<'PY'
from dataclasses import dataclass, field

import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.data import SyntheticDataHandler
from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.portfolio import Side
from quant.strategies import STRATEGY_REGISTRY


@dataclass
class DemoConfig:
    """This strategy's own config: the base stores it and reads no field."""

    PRE_LOAD_DAYS: int = 60
    INITIAL_CAPITAL: float = 100_000.0
    BASE_SLIPPAGE_FACTOR: float = 0.001
    instruments: list = field(
        default_factory=lambda: [EquityInstrument(symbol="SPY", venue="backtest")]
    )
    venue: str = "backtest"
    FAST_WINDOW: int = 5
    SLOW_WINDOW: int = 20


class DemoMAStrategy(StrategyBase):
    """Fast>slow -> BUY, fast<slow -> exit. One registry line."""

    name = "demo_ma"

    def __init__(self, config=None, *, bars=None):
        # The handler this strategy reads is its own attribute; the base has no
        # data slot. The declared venue is what its orders route on.
        self.config = config or DemoConfig()
        super().__init__(venue=self.config.venue)
        self.bars = bars

    async def fetch(self, venue, *, stop=None, run_start=None):
        """Read the daily window from the handler held as `self.bars`.

        One Delivered frame per closed bar: this generator IS the schedule.
        `venue` is for the session gate and fill routing — it serves no data.
        """
        instrument = self.config.instruments[0]
        grid = self.bars.get_data(
            instrument,
            "bars",
            "1d",
            pd.Timestamp("2000-01-01"),
            pd.Timestamp("2030-12-31"),
        )
        if grid is None or grid.empty:
            return
        at_least = (
            pd.Timestamp(run_start) if run_start is not None else grid.index.min()
        )
        for ts in grid.sort_index().index:
            if ts < at_least:
                continue
            window = self.bars.get_data(
                instrument, "bars", "1d", ts - pd.Timedelta(days=30), ts
            )
            yield Delivered(window, ts, "1d")

    def decide(self, data, portfolio):
        """One author body: exits for open positions, then entries."""
        if data.empty:
            return []
        close = data["Close"]
        fast = close.rolling(self.config.FAST_WINDOW).mean()
        slow = close.rolling(self.config.SLOW_WINDOW).mean()
        if len(fast) < 2 or pd.isna(fast.iloc[-1]) or pd.isna(slow.iloc[-1]):
            return []
        instrument = self.config.instruments[0]
        out = []
        for pos in portfolio.open_positions(self.name):
            if fast.iloc[-1] < slow.iloc[-1]:
                side = Side.SELL if pos.direction > 0 else Side.BUY
                out.append(
                    make_order(instrument, side, pos.qty, strategy=self.name,
                               tag="fast<slow")
                )
        if fast.iloc[-1] > slow.iloc[-1] and not portfolio.open_positions(self.name):
            out.append(make_order(instrument, Side.BUY, 100, strategy=self.name))
        return out


STRATEGY_REGISTRY["demo_ma"] = DemoMAStrategy  # one registry line

cfg = DemoConfig()
bt = Backtester(
    None,
    "2024-01-02",
    "2024-03-29",
    "SPY",
    initial_capital=cfg.INITIAL_CAPITAL,
    data_handler=SyntheticDataHandler(),
    strategy_build=lambda env: DemoMAStrategy(cfg, bars=env.handlers["bars"]),
)
trades = bt.run_backtest()
print("trade-log rows:", len(trades))
PY
```

```text
trade-log rows: 1
```

The backtester builds the run's replay handler over `data_handler` and
constructs the strategy with it before the run, so the strategy reads its window
exactly the way a live strategy reads its broker-backed handler. The driver
takes no strategy config: the four run knobs it does take
(`initial_capital`, `preload_days`, `data_delay`, `slippage`) are copied from
the config by the caller, as above.

To make a strategy resolvable by name, register it in the built-in
`STRATEGY_REGISTRY` (one line) or publish it under the `quant.strategies`
entry-point group in your own distribution — see `agents/strategy-sdk.md`.
Registration can also carry a `build=` instruction for a host that constructs
strategies it did not write; nothing in the SDK reads that instruction today (a
backtest composes through `strategy_build`, a live host constructs its own).

## 2. Add a data handler

A handler is a concrete object: a `kinds` tuple saying which series it answers
and a `get_data(instrument, kind, cadence, start, end, *, use_cache=True)`
returning the canonical bar frame. There is no protocol to implement and no base
class to inherit — a strategy reads it from its own attribute, and the handler
stays deterministic as long as its bars are adjusted and freed of still-forming
bars.

```bash
uv run python - <<'PY'
from quant.data import BARS_COLUMNS, SyntheticDataHandler
from quant.instruments import EquityInstrument

src = SyntheticDataHandler()
print("kinds:", src.kinds)
instrument = EquityInstrument(symbol="SPY", venue="backtest")
df = src.get_data(instrument, "bars", "1d", "2024-01-02", "2024-01-10")
print("columns:", df.columns.tolist())
print("canonical:", tuple(df.columns) == BARS_COLUMNS)
print("rows:", len(df))
PY
```

```text
kinds: ('bars',)
columns: ['Open', 'High', 'Low', 'Close', 'Volume']
canonical: True
rows: 7
```

Feed a handler of your own to the same runner the reference backtest uses:
`Backtester(..., data_handler=your_handler)` — the backtester wraps it in a
per-run replay handler (lazy load, resident frame, `searchsorted` windows) and
injects that into the strategy.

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


class ThrottledStrategy(StrategyBase):
    """One decision every three closed bars — an uneven, non-calendar cadence."""

    name = "throttled"
    venue = "backtest"

    def __init__(self, *, bars=None):
        super().__init__()
        self.bars = bars
        self.instruments = [EquityInstrument(symbol="SPY", venue="backtest")]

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
                continue  # one decision per three closed bars
            window = self.bars.get_data(
                instrument, "bars", "1d", ts - pd.Timedelta(days=10), ts
            )
            yield Delivered(window, ts, "1d")

    def decide(self, data, portfolio):
        return []


bt = Backtester(
    None, "2024-01-02", "2024-03-29", "SPY",
    data_handler=SyntheticDataHandler(),
    strategy_build=lambda env: ThrottledStrategy(bars=env.handlers["bars"]),
)
bt.run_backtest()
print("decisions over the window:", len(bt.strategy.records))
PY
```

```text
decisions over the window: 21
```

## 2c. Add a custom frame (non-bar data through `fetch`)

Non-bar data — a sentiment feed, an economic calendar, an account snapshot —
rides the same seam: `fetch` shapes the payloads and delivers them in the one
`Delivered` frame `decide` reads, so the same frame shape runs backtest and live
identically:

```bash
uv run python - <<'PY'
import pandas as pd

from quant.backtest.backtester import Backtester
from quant.core import Delivered, StrategyBase
from quant.data import SyntheticDataHandler
from quant.instruments import EquityInstrument
from quant.order import make_order


class SentimentStrategy(StrategyBase):
    """Delivers bars plus a hand-built sentiment value per decision."""

    name = "sentiment"
    venue = "backtest"

    def __init__(self, *, bars=None):
        super().__init__()
        self.bars = bars
        self.instruments = [EquityInstrument(symbol="SPY", venue="backtest")]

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


bt = Backtester(
    None, "2024-01-02", "2024-03-29", "SPY",
    data_handler=SyntheticDataHandler(),
    strategy_build=lambda env: SentimentStrategy(bars=env.handlers["bars"]),
)
trades = bt.run_backtest()
print("sentiment-gated entries:", len(trades))
PY
```

```text
sentiment-gated entries: 1
```

## 3. Add a venue

Subclass `BaseVenue` (or implement the `Venue` protocol), register it by name,
and resolve it the same way the built-in `alpaca` / `backtest` venues are. A
venue owns identity, session, account access and execution — never data. A live
venue also takes the broker `clients` ledger from its host and reads no
credentials itself:

```bash
uv run python - <<'PY'
from datetime import datetime, time
from quant.venue import BaseVenue, register_venue, venue_by_name


class CryptoVenue(BaseVenue):
    id = "crypto"

    def __init__(self, **kw):
        super().__init__(**kw,
                         default_open=time(9, 0), default_close=time(17, 0),
                         force_close_before_minutes=15,
                         treat_no_calendar_as_closed=False)


register_venue("crypto", CryptoVenue)
cv = venue_by_name("crypto")
print("open at 12:00:", cv.is_open_at(datetime(2024, 6, 3, 12, 0)))
print("open at 06:00:", cv.is_open_at(datetime(2024, 6, 3, 6, 0)))
print("serves data:", hasattr(cv, "get_data"))
PY
```

```text
open at 12:00: True
open at 06:00: False
serves data: False
```

A strategy's `fetch` reads the handler its host injected into it — a venue never
supplies bars.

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

from quant.venue import BacktestExecutionClient, BacktestVenue


class CustomClient(BacktestExecutionClient):
    """Custom fill logic over the typed-order seam."""

    def submit(self, order, *, now=None, cadence=None, reference_price=None):
        fill = super().submit(order, now=now, cadence=cadence)
        print("custom client saw:", order.side, order.quantity,
              fill.price if fill else None)
        return fill


client = CustomClient(
    ticker="SPY", logger=logging.getLogger("x"), df_manage=pd.DataFrame(),
)
venue = BacktestVenue(execution_client=client)
print("venue id:", venue.id)
print("execution client:", type(venue.execution_client).__name__)
PY
```

```text
venue id: backtest
execution client: CustomClient
```

The same story holds live: `AlpacaVenue` builds its execution client
(`LiveExecutionClient`, in `quant/venue/live.py`) from the injected clients
ledger, and that client reconciles broker fills into a `Portfolio` (see
`agents/portfolio.md`). Divergences between backtest and live are then
attributable only to the venue client.

## 5. Build on observability

Observability is spans + an emit hook. An extended monitor is just a sink.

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

# the same Span primitive the pipeline uses, pointed at your sink:
with Span(SpanName.MAIN_LOOP_LAG, emit=hb.emit):
    pass

print("heartbeats:", len(hb.rows))
PY
```

```text
heartbeats: 1
```

`SpanName` is the closed key set — producers and consumers share it, so your
monitor reads the exact rows backtest and live produce (age ∥ duration kept
distinct). No pipeline modification needed. The shipped telemetry lane
(`quant.monitor`) is one such consumer: `configure_telemetry(...)` returns an
emit hook for the OpenTelemetry metric, log and trace lanes.

## Where each seam lives

| Seam | Contract | Reference |
|---|---|---|
| Strategy | `StrategyBase` (`fetch`/`decide`/`run`) + one registry / entry-point line | `quant.core` |
| Data handler | a concrete object with `kinds` + `get_data(instrument, kind, cadence, start, end)`; owned by the strategy that reads it | `quant.data` |
| Venue | `Venue` / `BaseVenue`, registered by name; session + account + execution, no data | `quant.venue` |
| Execution client | `submit(order, now=…, cadence=…) -> Fill`; backtest fills simulated in `quant.venue.backtest`, live fills reconciled in `quant.venue.live` | `quant.venue` |
| Observability | `Span` + `Emitter`; the telemetry lane is `quant.monitor` | `quant.observability` |
| Portfolio | fills-only state machine | `quant.portfolio` |

Each seam's invariants and extension points are detailed in its `agents/*.md`
doc — see the index in `AGENTS.md`.
