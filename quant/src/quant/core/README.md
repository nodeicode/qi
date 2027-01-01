# quant/core — strategy-driven decision core

One decision pipeline shared by **backtest** (`quant/src/quant/backtest/`)
and **live** (a host of your own; `examples/live_host.py` is the recipe).

## Why

Before `quant/core`, the shared decision path lived in a `TradingEngine`
orchestrator with a typed node pipeline; any change to scheduling, data
serving, or submission had to stay in lock-step in both environments.

Today the strategy IS the pipeline. `StrategyBase` (this package) owns the
whole decision loop: the strategy writes an async-generator data entry
(`fetch`) that reads windows from the handlers the strategy holds and yields
one `Delivered` frame per decision, a single author body (`decide`) that
generates entries and evaluates the portfolio's open positions for exits, and
an inherited `run` that consumes `fetch` serially — session gate, author body,
venue submission, deterministic record. Backtest and live execute the exact
same `run`; the only differences are the data handlers the strategy was
constructed with and the venue object (its session calendar and execution
client):

| | Backtest | Live |
|---|---|---|
| **Venue** | backtest session calendar, simulated fills | live session calendar, venue execution client |
| **Data** | a replay handler passed to the strategy's constructor by `Backtester` | a broker-backed handler passed the same way by the host |
| **Decision body** | `strategy.decide(data, portfolio)` | same `decide` — identical |
| **Record** | deterministic record | deterministic record — identical shape |

## One run, end to end (`strategy.run(venue)`)

The caller drives a single method — `run(venue, stop=)` — shared verbatim by
backtest and live. There is no executor in the middle: the `venue` object is
the only environment difference (its session calendar gates intraday frames,
its `execution_client` fills orders), plus the data handlers the host
constructed the strategy with. A venue never serves market data. This is the
parity guarantee: strategy-authored `fetch` produces the same frames in both
environments (the strategy reads data the same way, from its own handlers),
and everything environment-specific lives on the venue or in an injected
handler.

```
fetch(venue)          async generator: read its own handler, yield one
                      Delivered(data, now, cadence) per decision
run(venue, stop=)     consume fetch serially →
  session gate          intraday frames gated by venue.is_open_at; daily-or-
                        longer frames always run
  decide(data, ...)     author body → typed Order items
  submit                venue.execution_client.submit(order, now, cadence)
  record                deterministic decision record (no wall-clock stamps)
```

Construction validates only what the pipeline needs: `fetch`/`decide` must
exist and the declared venue id must be registered — each failure names what
is wrong. The base reads no strategy config at all: a strategy owns its config
(its own dataclass, its own field names) and states its venue explicitly
(`super().__init__(venue=...)` or a class attribute). Nothing in the engine
imports a config type, and `self.config` is the strategy's own business.

## Data handlers

The base carries no data slot: `StrategyBase` never stores, accepts or reads a
handler. A strategy that reads market data owns the handlers it needs as its
own attributes — one, or several (bars from one handler, quotes from another,
a reference series from a third), because only the strategy knows how many
series its decisions need. They arrive through the strategy's own constructor
(`def __init__(self, config, *, bars=None)`), so the instance is complete when
it exists and no host can leave it half-wired.

The hosts are the composition roots and inject those handlers:

- **`Backtester`** builds one replay handler per data role for the run and,
  when the caller passes `strategy_build=lambda env: MyStrategy(cfg,
  bars=env.handlers["bars"])`, constructs the strategy with them (`env` is a
  `BacktestEnv`: the named `handlers`, the served `window`, the run
  `start`/`end` — the strategy's config is not in there; the builder already
  holds whatever object it wants to pass). A strategy passed ready-made keeps
  the handlers it was constructed with.
- **A live host** builds one broker-backed handler per data role ("bars",
  "quotes", …) and constructs each strategy itself, either directly or by
  following the builder its registry entry declares with an environment object
  of the host's own (`handlers`, `client_name`, `config`). A role is what a
  strategy reads, not which venue serves it, so the same builder works in both
  environments.

A host that did not write the strategy learns how to build it from
`quant.strategies.register_strategy(name, cls, build=...)` — nothing is guessed
from the instance. A strategy that reads nothing registers no builder and is
constructed with no arguments.

## Assets

All asset classes flow through the same run. The strategy declares typed
instruments; the venue's execution client resolves the contract facts (lot,
multiplier, tick size) and fills the order. Sizing is **strategy-owned**: the
author body computes the target quantity from instrument contract facts and
the portfolio, then builds the typed order via `make_order(instrument, …)`
(see `quant.strategies` `size_equity_lot` / `size_futures_margin`).

## Surface

- **`StrategyBase`** (`quant.core.strategy`) — the one class owning the loop:
  `fetch` / `decide` / `run` / `records` (deterministic per-frame records).
- **`Delivered`** (`quant.core.strategy`) — one frame `fetch` yields: `data`,
  `now` (tz-naive UTC), `cadence` (plain per-subscribe string).
- **`PositionDict`** (`quant.utils.positions`, re-exported here) — the legacy
  position-mapping helper. Handlers are plain objects the strategy holds (see
  [Data handlers](#data-handlers)) — there is no shared data protocol class,
  no locator, and no such thing is owned by the venue.
- **Leaf helpers** (`quant.core._utils` unless noted)
  - `tick_dispatch_ns` / `set_tick_dispatch_ns` — the host's dispatch-jitter
    context read by the monitor plane
  - `_trim_incomplete_daily_bar` — the backtest data handler's daily-closure trim
  - `closed_bar_asof` / `bar_close_utc` / `is_daily_cadence` — bar-clock math
    (`quant.utils.time`)
  - `Span` / `SpanName` / `span_key` / `SPAN_KEYS` — the telemetry surface
    (`quant.observability`)

## Usage

### Live (a host of your own)
The SDK ships no runtime, so the host builds the strategy with the
broker-backed handler it constructed and calls
`asyncio.run(strategy.run(venue, stop=stop_event))` in a loop it controls — no
shared engine or tick. `examples/live_host.py` is the runnable recipe.

### Backtest
```python
from quant.backtest.backtester import Backtester

# The backtester builds the run's replay handler, constructs the strategy with
# it, then drives the strategy's own run once; the venue simulates fills and
# prices exits in tradable space (adjusted bars for decisions, raw close for
# execution). The run is described by explicit knobs — starting capital,
# pre-load window, feed delay, slippage — not by a strategy config: a run that
# should mirror a strategy's live assumptions passes the same numbers.
bt = Backtester(
    cfg,                       # or None with a strategy_build below
    start,
    end,
    symbol,
    initial_capital=100_000.0,
    preload_days=60,
    data_delay=0,
    slippage=0.001,
    data_handler=...,
    strategy_build=lambda env: MyStrategy(cfg, bars=env.handlers["bars"]),
)
trades = bt.run_backtest()
```