# quant/core — Trading Engine

Centralized decision logic shared by **backtest** (`quant/src/quant/backtest/`)
and **live** (the trader in `quant/live/trader.py`).

## Why

Before `quant/core`, decisions were implemented independently in the
backtester classes and in the live trader. Any change had to be mirrored in
both places — and they inevitably diverged.

`TradingEngine` is the single class that runs one deterministic decision path
in both environments. Callers own *execution* (simulated fills vs. a venue
client). Backtest and live execute the exact same typed node pipeline — the
only difference is the venue object (its data source, session calendar, and
execution client):

| | Backtest | Live |
|---|---|---|
| **Venue** | backtest session calendar, simulated fills | live session calendar, venue execution client |
| **Bars** | served from the seeded handler per bar | served from the live data source per cycle |
| **Decision body** | `strategy.decide(events, portfolio)` | same `decide` — identical |
| **Transcript** | deterministic record | deterministic record — identical shape |

## Pipeline

```mermaid
flowchart TB
    subgraph CALLER["Caller (Backtester or Trader)"]
        BT["Backtester<br/><i>per bar, historical</i>"]
        LT["trader.py<br/><i>per interval, real-time</i>"]
    end

    subgraph ENGINE["TradingEngine  (quant/core/engine.py)"]
        direction TB

        subgraph STEP1["1. Resolve"]
            RES["ResolveSubscriptions (declared (inst, datatype, cadence))"]
        end

        subgraph STEP2["2. Scheduling + Gate"]
            DD["DetermineDue (cadence or custom rule)"]
            GS["GateBySession (venue session calendar, pinned)"]
            DD --> GS
        end

        subgraph STEP3["3. Serve + Shape"]
            SB["ServeBars (closed adjusted bars)"]
            SE["ShapeEvents (typed events + read-only portfolio)"]
            SB --> SE
        end

        subgraph STEP4["4. Author body + Submit"]
            DE["strategy.decide(events, portfolio)"]
            SUB["SubmitDecisions (typed Order/ExitIntent)"]
            DE --> SUB
        end

        STEP1 --> STEP2
        STEP2 -->|"due"| STEP3
        STEP3 --> STEP4
        STEP4 -->|"fills"| TR["Transcript (deterministic record)"]
    end

    subgraph EXECUTION["Execution (differs)"]
        FILL["Fill Simulation<br/><i>backtest: simulated fill</i><br/><i>live: venue execution client</i>"]
    end

    BT -->|bar loop| STEP1
    LT -->|interval trigger| STEP1
    STEP4 --> FILL
```

## One tick, end to end (`process_strategy`)

The caller above the pipeline is a single method —
`process_strategy(strategy, now, venue)` — shared verbatim by backtest and
live. There is no executor protocol anymore: the `venue` object is the only
environment difference (its session calendar gates the run, its `data_source`
serves bars, its `execution_client` fills orders). This is the parity
guarantee: any behavior that must match in backtest and live lives in the
typed node pipeline; anything environment-specific lives on the venue.

```
1. ResolveSubscriptions   declared (instrument, datatype, cadence) list
2. DetermineDue           cadence-advanced (or custom-rule) due subscriptions
3. GateBySession          venue session calendar gates intraday bars (pinned)
4. ServeBars              closed adjusted bars via get_data(subscription, ...)
5. ShapeEvents            typed Events + injected read-only portfolio
6. Decide                 strategy.decide(events, portfolio)  [author body]
7. SubmitDecisions        typed Order/ExitIntent → execution client
8. Transcript             deterministic decision record
```

The live execution client (the live venue's `quant.venue.live.LiveExecutionClient`)
submits every typed order the author body builds, gating on the venue session
and reconciling (partial) fills into the shared Portfolio. The legacy per-asset
class executor dispatch was absorbed into that one client.

## Asset Classes

All asset classes flow through the same pipeline. The strategy declares typed
instruments and subscriptions; the venue's execution client resolves the
contract facts (lot, multiplier, tick size) and fills the order:

| Instrument | Fill Model |
|---|---|
| Equity | simulated fill (backtest) / venue client (live) |
| Future | linear single-leg via the unified path |
| Option / Spread / IC | through the venue client's contract resolution |

Sizing is **strategy-owned**: the author body computes the target quantity
from instrument contract facts (lot, multiplier, margin) and the portfolio,
then builds the typed order via `make_order(instrument, …)` (see
`quant.strategies` `size_equity_lot` / `size_futures_margin`). The legacy
`quant.core.sizing` registry and signal-string routing are deleted; there is
no `route(signal)` / `build_position_dict` request schema anywhere on the
decision path.

## Key Methods & Nodes

The decision path is a typed, acyclic **node pipeline** (`quant.core.nodes`)
in pinned `NODE_ORDER` — ResolveSubscriptions → DetermineDue → GateBySession →
ServeBars → ShapeEvents → decide → SubmitDecisions → Transcript —
topologically identical in backtest and live (parity is the arrows). Only the
*bodies* of the replaceable nodes are strategy-selectable: `DetermineDue`
custom scheduling rules and data adapters at the ServeBars→ShapeEvents seam;
the venue-session gate (`GateBySession`) is pinned and never replaceable. The
strategy's config declares node overrides via `node_bodies` (custom
scheduling) and `data_adapters` (non-subscription feeds).

### Node defaults (`quant.core.nodes`)
- **`ResolveSubscriptionsNode`** — the strategy's declared `(instrument, datatype, cadence)` list
- **`DetermineDueNode` / `SchedulingRuleNode`** — cadence-advanced (or custom-rule) due subscriptions
- **`GateBySessionNode`** (pinned) — venue session calendar gates intraday bars; daily bars always run
- **`ServeBarsNode`** — serves closed adjusted bars through `get_data(subscription, start, end)`
- **`ShapeEventsNode`** — typed `Events` + the injected read-only portfolio (always constructed)
- **`DecideNode`** — the author body `strategy.decide(events, portfolio)` inside the `DECIDE` span
- **`SubmitDecisionsNode`** — submits typed `Order`/`ExitIntent`; loud-rejects untyped items
- **`TranscriptNode`** — appends the deterministic decision record

### Engine surface (`quant.core.engine`)
- **`process_strategy(strategy, now, venue)`** — one processing tick over the pipeline
- **`warmup(now)`** — best-effort pre-open cache warm (off the decision path; non-SLO `warmup_total_ns` span)
- **`submit_decisions(venue, decisions, ...)`** — public submit seam that delegates to `SubmitDecisionsNode`

### Leaf helpers (`quant.core._utils` unless noted)
- **`tick_dispatch_ns` / `set_tick_dispatch_ns`** — the trader's dispatch-jitter context read by the monitor plane
- **`_trim_incomplete_daily_bar`** — the backtest data handler's daily-closure trim
- **`closed_bar_asof` / `bar_close_utc` / `is_daily_cadence`** — bar-clock math (`quant.utils.time`)
- **`Span` / `SpanName` / `span_key` / `SLO_SPAN_KEYS`** — the telemetry surface (`quant.observability`)

## Usage

### Live (trader.py)
```python
from quant.core.engine import TradingEngine

# Constructor is (strategy, data_handler) — config comes from strategy.config;
# monitor_emit is the optional live hook (trader wires the monitor emitter).
engine = TradingEngine(strategy, data_handler, monitor_emit=monitor_emit)

# One full tick runs the node pipeline; the venue's session calendar gates it
# and its execution client fills the typed orders the author body builds.
engine.process_strategy(strategy, now, venue)
```

### Backtest
```python
from quant.backtest.backtester import Backtester

# The backtester drives engine.process_strategy(strategy, now, venue) per bar
# through the backtest venue; the venue simulates fills and prices exits in
# tradable space (adjusted bars for decisions, raw close for execution).
trader = Backtester(cfg, strategy, start, end, symbol, data_handler=...)
trades = trader.run_backtest()
```
