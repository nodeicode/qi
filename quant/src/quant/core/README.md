# quant/core — strategy-driven decision core

One decision pipeline shared by **backtest** (`quant/src/quant/backtest/`)
and **live** (the trader in `quant/live/trader.py`).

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
same `run`; the only differences are the data handlers the strategy was bound
to and the venue object (its session calendar and execution client):

| | Backtest | Live |
|---|---|---|
| **Venue** | backtest session calendar, simulated fills | live session calendar, venue execution client |
| **Data** | a replay handler bound via `strategy.bind_data(source)` | a broker-backed handler bound the same way |
| **Decision body** | `strategy.decide(data, portfolio)` | same `decide` — identical |
| **Record** | deterministic record | deterministic record — identical shape |

## One run, end to end (`strategy.run(venue)`)

The caller drives a single method — `run(venue, stop=)` — shared verbatim by
backtest and live. There is no executor in the middle: the `venue` object is
the only environment difference (its session calendar gates intraday frames,
its `execution_client` fills orders), plus the data handlers the host bound to
the strategy before the run. A venue never serves market data. This is the
parity guarantee: strategy-authored `fetch` produces the same frames in both
environments (the strategy reads data the same way, from its own handlers),
and everything environment-specific lives on the venue or in a bound handler.

```
fetch(venue)          async generator: read a bound handler, yield one
                      Delivered(data, now, cadence) per decision
run(venue, stop=)     consume fetch serially →
  session gate          intraday frames gated by venue.is_open_at; daily-or-
                        longer frames always run
  decide(data, ...)     author body → typed Order items
  submit                venue.execution_client.submit(order, now, cadence)
  record                deterministic decision record (no wall-clock stamps)
```

Construction validates the declarative surface: `config` must be a
`BaseStrategyConfig` instance, `fetch`/`decide` must exist, and the declared
venue id must be registered — each failure names what is wrong.

## Data handlers

The base carries no data slot: `StrategyBase` never stores, accepts or reads a
handler. A strategy that reads market data owns the handlers it needs as its
own attributes — one, or several (bars from one handler, quotes from another,
a reference series from a third), because only the strategy knows how many
series its decisions need. The host convention is duck-typed: a strategy that
wants its handler attached defines `bind_data(source)` and keeps the argument
on an attribute of its own choosing, and the trader and the backtester call it
before the run when the method exists. A strategy that reads nothing defines
neither.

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
  and no such thing is owned by the venue.
- **Leaf helpers** (`quant.core._utils` unless noted)
  - `tick_dispatch_ns` / `set_tick_dispatch_ns` — the trader's dispatch-jitter
    context read by the monitor plane
  - `_trim_incomplete_daily_bar` — the backtest data handler's daily-closure trim
  - `closed_bar_asof` / `bar_close_utc` / `is_daily_cadence` — bar-clock math
    (`quant.utils.time`)
  - `Span` / `SpanName` / `span_key` / `SPAN_KEYS` — the telemetry surface
    (`quant.observability`)

## Usage

### Live (trader.py)
The trader runs each strategy in its own worker thread:
`asyncio.run(strategy.run(venue, stop=stop_event))` — no shared engine or tick.

### Backtest
```python
from quant.backtest.backtester import Backtester

# The backtester binds a replay handler to the strategy (through the
# strategy's own bind_data), then drives the strategy's own run once; the
# venue simulates fills and prices exits in tradable space (adjusted bars for
# decisions, raw close for execution).
trader = Backtester(cfg, strategy, start, end, symbol, data_handler=...)
trades = trader.run_backtest()
```