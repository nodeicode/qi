# quant/core — StrategyBase

The one decision pipeline shared by **backtest** (`quant/src/quant/backtest/`)
and **live** (the trader in `quant/live/trader.py`): `StrategyBase`, the
strategy primitive. Each strategy IS the pipeline — there is no separate engine
object.

## Why

Before `StrategyBase`, decisions were orchestrated by a `TradingEngine`
running a typed node pipeline. That engine is deleted: the strategy class now
owns `fetch` (its data entry / cadence), `decide` (its author body), and the
inherited `run` loop (queue → venue session gate → decide → venue submission →
decision record). Callers own only *delivery* (stamps) and the venue
(simulated fills vs a venue client). Backtest and live execute the exact same
`run` — the only difference is the venue object (its data source, session
calendar, and execution client):

| | Backtest | Live |
|---|---|---|
| **Venue** | backtest session calendar, simulated fills | live session calendar, venue execution client |
| **Bars** | served from the seeded handler per stamp | served from the live data source per cycle |
| **Decision body** | `strategy.fetch(now, venue)` + `strategy.decide(data, portfolio)` | same `fetch` + `decide` — identical |
| **Record** | deterministic decision record | deterministic decision record — identical shape |

## The run loop (`StrategyBase.run`)

`StrategyBase.run(venue, source)` is shared verbatim by backtest and live. For
each delivery stamp it calls `fetch(now, venue)` (the strategy's own cadence /
data entry, which publishes settled frames into its per-strategy queue), then
drains the published frames: venue session gate → `decide(data, portfolio)` →
submit typed `Order`s to `venue.execution_client` → append the decision record.
There is no executor protocol: the `venue` object is the only environment
difference. This is the parity guarantee.

```
1. fetch(now, venue)     strategy's cadence/data entry: publish settled frames
2. session gate         venue.is_open_at gates intraday frames (daily bars run)
3. decide(data, pf)     author body: entries + exits → typed Orders
4. submit               typed Orders → venue.execution_client (fill clock venue-owned)
5. record               deterministic decision record (strategy.records)
```

In backtest the backtester drives `run(venue, [ts])` synchronously over the
closed-bar timeline; live the trader spawns one self-driving `run` loop per
strategy across its thread pool. The live execution client (`quant.venue.live`
`LiveExecutionClient`) submits every typed order the author body builds, gating
on the venue session and reconciling (partial) fills into the shared Portfolio.
The legacy per-asset class executor dispatch was absorbed into that one client.

## Warm start (`backfill`)

`backfill(venue)` is a best-effort, off-path pre-warm: it reads the declared
feeds' lookback windows through the venue's data source so the first live run
after market open serves from a backfilled store. A failure leaves the first
run cold.

## Asset Classes

All asset classes flow through the same `run`. The strategy declares typed
instruments and feeds; the venue's execution client resolves the contract
facts (lot, multiplier, tick size) and fills the order:

| Instrument | Fill Model |
|---|---|
| Equity | simulated fill (backtest) / venue client (live) |
| Future | linear single-leg via the unified path |
| Option / Spread / IC | through the venue client's contract resolution |

Sizing is **strategy-owned**: the author body computes the target quantity
from instrument contract facts (lot, multiplier, margin) and the portfolio,
then builds the typed order via `make_order(instrument, …)` (see
`quant.strategies` `size_equity_lot` / `size_futures_margin`). There is no
signal-string routing and no `build_position_dict` request schema anywhere on
the decision path.

## Key surface

### `StrategyBase` (`quant/core/strategy.py`)
- **`fetch(now, venue)`** — data entry: publish the settled frames decisions
  need at the strategy's OWN cadence (bar alignment via `next_closed` /
  `closed_bar_asof` is a choice, never a mandate; an empty publish = not due).
- **`decide(data, portfolio)`** — the one author body: generate entries and
  evaluate the portfolio's open positions for exits; returns typed `Order`s
  (an exit/reduce is an opposite-side `Order` sized by the author).
- **`run(venue, source)`** — the whole pipeline (fetch → session gate →
  decide → submit → record); inherited, never reimplemented.
- **`publish(feed, data, *, now)`** / **`next_closed(feed, now)`** /
  **`advance_closed(feed, boundary)`** — the pub/sub queue seam `fetch` uses
  (publish the window, then record the delivered boundary via `advance_closed`
  so a failed read is re-offered).
- **`backfill(venue)`** — off-path warm start via
  `DataSourceProtocol.get_data(feed, start, end)`.
- **`records`** — the deterministic decision record of the run (one entry per
  dispatched frame: now, feed key, decisions, fills).

### Helpers
- **`tick_dispatch_ns` / `set_tick_dispatch_ns`** — the trader's dispatch-jitter
  context, now in `quant.live.utils`.
- **`_trim_incomplete_daily_bar`** — the backtest data handler's daily-closure
  trim, now in `quant.data._times`.
- **`closed_bar_asof` / `bar_close_utc` / `is_daily_cadence`** — bar-clock math
  (`quant.utils.time`).
- **`Span` / `SpanName` / `span_key` / `SLO_SPAN_KEYS`** — the telemetry surface
  (`quant.observability`).

## Usage

### Live (trader.py)
```python
from quant.core import StrategyBase
from quant.venue import AlpacaVenue

# The strategy is constructed once; the trader (or any host) supplies the venue
# and delivery stamps. run() owns the whole decision path.
strategy = MyStrategy(cfg)
asyncio.run(strategy.run(alpaca_venue, live_stamps))
```

### Backtest
```python
from quant.backtest.backtester import Backtester

# The backtester drives strategy.run(venue, [ts]) synchronously per closed-bar
# stamp through the backtest venue; the venue simulates fills and prices exits
# in tradable space (adjusted bars for decisions, raw close for execution).
trader = Backtester(cfg, strategy, start, end, symbol, data_handler=...)
trades = trader.run_backtest()
```
