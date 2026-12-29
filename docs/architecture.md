# Architecture — the one pipeline, and the primitives behind it

Qi's core claim is **parity by construction**: the same decision pipeline runs
byte-for-byte in backtest and live, so research results are truthful previews
of live behavior. This doc explains the shape that makes that true — the one
pipeline, the environment seam, and the closed set of primitives it composes.
For the deeper invariants and verification detail, see
`docs/whitepaper-backtest-live-drift.md` and `docs/evaluation-methodology.md`.

## 1. The one pipeline

```
data handler ──feed──▶ strategy.fetch ──▶ StrategyBase.run(venue)
(a concrete source the        │  per frame: session gate → portfolio snapshot
 host injected)               │  from the venue → decide(data, portfolio) →
                              │  submit typed orders → deterministic record
                              ▼  (streamed to the monitor)
                           Venue  ◀── identity + session + account + execution
                              │      (a venue never serves data)
                    ┌─────────┴─────────┐
              BacktestVenue         AlpacaVenue
              (simulated fills)     (broker fills) ──▶ Portfolio (fills-only)
```

- **Strategy base** (`quant.core.strategy.StrategyBase`) owns the deterministic
  decision path: its `run(venue)` consumes the strategy-authored `fetch` (an
  async generator that awaits the feed of the handler injected onto it) and per
  frame gates by session, snapshots the portfolio from the venue, drives the
  author body `decide(data, portfolio)`, submits typed orders to the venue, and
  appends the deterministic record — identical in both environments. Delivery is
  push: the handler waits on the market, the strategy reacts, and the run owns
  cancellation.
- **The injected data handler** is one environment difference: a broker-backed
  live handler (live bar stream + disk cache + in-memory store) or a replay
  handler over the run window, both offering `feed` (one decision frame per
  settled bar) and `get_data` (a research window). There is no shared data
  protocol; each handler is concrete and the strategy calls the one it was
  given.
- **Venue** is the other environment difference: a broker-and-session unit that
  answers `session_for`, derives the account, and exposes an
  `execution_client`. In backtest (BacktestVenue) the client simulates fills;
  live (AlpacaVenue) it reconciles broker fills into the same Portfolio. A venue
  never holds or serves data. Because the differences are *only* these two, drift
  is attributable to the venue client or the handler, not the pipeline.
- **Determinism** is enforced architecturally and by test: two-process golden
  replay (`test_determinism_two_process.py`) plus golden regression
  (`test_golden_example_equity.py` / `test_golden_regression.py`) prove the
  decision sequence is a pure function of (strategy, config, bars, venue
  effects).

## 2. The invariants that hold it together

1. **One pipeline** — backtest and live both run `StrategyBase.run(venue)`;
   only the environment differs (the venue's execution client and account, and
   the concrete data handler the host injects).
2. **Adjusted bars** — signals run on adjusted bars only; `Raw_Close` is
   backtest-only execution.
3. **Event-driven delivery** — the strategy's `fetch` awaits the handler's
   feed and yields one frame per settled bar; the handler waits, the consumer
   reacts, and nothing on the consumer path polls, sleeps, or reads a clock.
4. **Determinism** — pipeline decisions are a pure function of inputs, guarded
   the golden two-process test.
5. **Import layering is enforced by a test** — `quant.utils` is a leaf;
   `quant.backtest` / `quant.strategies` are terminal leaves; a sanctioned
   cross-leaf import carries an inline `# layering-ok`.

## 3. The closed primitives (counted set)

Qi exposes a small, closed set of primitives (D11). Membership is derived by
test, not taste:

| # | Primitive | Home | Parity-sensitive |
|---|---|---|---|
| 1 | venue | `quant.venue` | yes |
| 2 | portfolio | `quant.portfolio` | yes |
| 3 | position | `quant.portfolio` | yes |
| 4 | instrument | `quant.instruments` | yes (ontology root) |
| 5 | observability | `quant.observability` | no (universal) |
| 6 | config | `quant.config` | no (universal) |
| 7 | data | `quant.data` | no (universal) |
| 8 | engine | `quant.core.strategy` | yes |

**Replaceable** (guarded by conformance): venue, data handler, execution client,
instrument. **Pinned**: the decision sequence (`StrategyBase.run`) and
portfolio/position accounting — this is where parity lives, so it is the least
replaceable. Anything narrow,
non-universal, or alpha-specific (caches, clocks, the strategy itself) is
deliberately **not** a primitive.

## 4. Moving parts and where they live

| Area | Path |
|---|---|
| Decision engine + sizing | `quant/src/quant/core/` |
| Data source + MemBars fast path + cache | `quant/src/quant/data/` |
| Backtest driver, fill simulation, metrics | `quant/src/quant/backtest/` |
| Strategy registry / entry points + reference strategy | `quant/src/quant/strategies/` |
| Trader loop, strategy loader, monitor, session | `quant/src/quant/live/` |
| Runtime-config backends | `quant/src/quant/config/` |
| Portfolio / position state machines | `quant/src/quant/portfolio/` |
| Venue (broker + session unit) | `quant/src/quant/venue/` |
| Instrument ontology | `quant/src/quant/instruments/` |
| Spans + emitter | `quant/src/quant/observability.py` |

## 5. Concurrency / live shape

- The trader's supervisor polls a **passive, version-checked config** every
  loop cycle (`ConfigSync`); applied changes rebalance the strategy book,
  no restarts (spec `runtime-config`). Each strategy runs once as a task on one
  shared event loop (`strategy.run(venue, stop=...)`), and a run waiting for a
  bar holds no thread — nothing polls or restarts a strategy, and a run that
  ends on its own is reported rather than revived. A config change is applied
  on that loop, so the book cannot mutate mid-decision.
- Config backends are **local-first** (file / env) — zero AWS by default — with
  SSM as an opt-in prod backend (`quant[ssm]`), resolved lazily so
  `import quant.config` never imports boto3.
- Live state is the broker account, read through the venue — there is no
  `trader_state.json` snapshot file.

## 6. Extending without forking

Extensibility is concrete seams + registry lines — see `docs/extensibility.md`
for runnable recipes (add strategy / data source / venue / execution client /
build on observability) and the `agents/*.md` index in `AGENTS.md` for each
subsystem's invariants and extension points.

## Verification surface

- `test_determinism_two_process.py` — identical decisions across two processes.
- `test_golden_example_equity.py` / `test_golden_regression.py` — frozen
  end-to-end output for the reference strategy / a synthetic strategy.
- `test_import_layering.py` — the one-way dependency contract.
- The library's offline path (`Backtester` + `SyntheticDataHandler`) exercises the
  pipeline against synthetic bars — see `docs/quickstart.md`.