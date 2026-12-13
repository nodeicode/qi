# Architecture — the one pipeline, and the primitives behind it

Qi's core claim is **parity by construction**: the same decision pipeline runs
byte-for-byte in backtest and live, so research results are truthful previews
of live behavior. This doc explains the shape that makes that true — the one
pipeline, the environment seam, and the closed set of primitives it composes.
For the deeper invariants and verification detail, see
`docs/whitepaper-backtest-live-drift.md` and `docs/evaluation-methodology.md`.

## 1. The one pipeline

```
strategy ──▶ StrategyBase.run(venue, source)
                │  per delivery stamp: fetch(now, venue) → publish frames →
                │  gate by session → decide(data, portfolio) → submit orders →
                │  decision record
                ▼
                 Venue  ◀── the ONLY environment difference
          (id + session calendar + data source + execution client)
                │
        ┌───────┴─────────┐
   BacktestVenue       AlpacaVenue
   (simulated fills)   (broker fills) ──▶ Portfolio (fills-only state machine)
```

- **Strategy** (`quant.core.strategy.StrategyBase`) owns the deterministic
  decision path: its inherited `run` consumes the frames its `fetch` published
  into a per-strategy queue, gates each frame by the venue session calendar,
  drives the author body `decide(data, portfolio)`, submits typed orders to
  the venue, and appends a decision record — identical in both environments.
  Cadence is strategy-owned: bar alignment is a choice `fetch` makes, never a
  mandate.
- **Venue** is the single environment seam: a broker-and-session unit that
  answers `session_for`, holds a `data_source`, and exposes an
  `execution_client`. In backtest (`BacktestVenue`) the client simulates fills;
  live (`AlpacaVenue`) it reconciles broker fills into the same Portfolio.
  Because the seam is *only* there, drift is attributable to the venue client,
  not the run path.
- **Determinism** is enforced architecturally and by test: two-process golden
  replay (`test_determinism_two_process.py`) plus golden regression
  (`test_golden_example_equity.py` / `test_golden_regression.py`) prove the
  decision sequence is a pure function of (strategy, config, frame stream,
  venue effects).

## 2. The invariants that hold it together

1. **One pipeline** — backtest and live both run `StrategyBase.run`; only the
   venue differs.
2. **Adjusted bars** — signals run on adjusted bars only; `Raw_Close` is
   backtest-only execution.
3. **Strategy-owned cadence** — the strategy's `fetch` decides when and what it
   publishes (closed-bar alignment is one option, not a mandate); the venue
   session calendar gates each dispatched run; no intra-body data fetches or
   ad-hoc clocks.
4. **Determinism** — run decisions are a pure function of inputs, guarded by
   the golden two-process test.
5. **Import layering is enforced by a test** — `quant.utils` is a leaf;
   `quant.backtest` / `quant.strategies` are terminal leaves; a sanctioned
   cross-leaf import carries an inline `# layering-ok`.

## 3. The closed primitives (counted set)

Qi exposes a small, closed set of primitives. Membership is derived by
test, not taste:

| # | Primitive | Home | Parity-sensitive |
|---|---|---|---|
| 1 | venue | `quant.venue` | yes |
| 2 | portfolio | `quant.portfolio` | yes |
| 3 | position | `quant.portfolio` | yes |
| 4 | instrument | `quant.instruments` | yes (ontology root) |
| 5 | observability | `quant.observability` | no (universal) |
| 6 | config | `quant.config` | no (universal) |
| 7 | data | `quant.data` / `DataSourceProtocol` | no (universal) |
| 8 | strategy | `quant.core` (`StrategyBase`) | yes |

**Replaceable** (guarded by conformance): venue, data source, execution client,
instrument. **Pinned**: the strategy-owned run path and portfolio/position
accounting — this is where parity lives, so it is the least replaceable.
Anything narrow, non-universal, or alpha-specific (caches, clocks, the
strategy's author body itself) is deliberately **not** a primitive.

## 4. Moving parts and where they live

| Area | Path |
|---|---|
| StrategyBase (fetch/decide/run) + protocols | `quant/src/quant/core/` |
| Data source + MemBars (bounded per-feed store) + cache | `quant/src/quant/data/` |
| Backtest driver, fill simulation, metrics | `quant/src/quant/backtest/` |
| Strategy registry / entry points + reference strategy | `quant/src/quant/strategies/` |
| Thin multi-threaded trader supervisor, monitor, config | `quant/src/quant/live/` |
| Runtime-config backends | `quant/src/quant/config/` |
| Portfolio / position state machines | `quant/src/quant/portfolio/` |
| Venue (broker + session unit) | `quant/src/quant/venue/` |
| Instrument ontology | `quant/src/quant/instruments/` |
| Spans + emitter | `quant/src/quant/observability.py` |

## 5. Concurrency / live shape

- The trader is a **thin multi-threaded supervisor**: one self-driving
  `StrategyBase.run` loop per strategy, fanned across a `ThreadPoolExecutor`
  and warm-started via `backfill`. It holds no engines and drives no shared
  per-minute heartbeat.
- A passive, version-checked config poller applies runtime config updates
  (`ConfigSync`) between loop changes — strategies are added/removed without
  restarting peers (spec `runtime-config`).
- Config backends are **local-first** (file / env) — zero AWS by default — with
  SSM as an opt-in prod backend (`quant[ssm]`), resolved lazily so
  `import quant.config` never imports boto3.
- Live account state is read from the broker through the venue's account access
  — the broker is the source of truth; no local `trader_state.json` snapshot is
  read or written.

## 6. Extending without forking

Extensibility is protocol seams + registry lines — see `docs/extensibility.md`
for runnable recipes (add strategy / data source / venue / execution client /
build on observability) and the `agents/*.md` index in `AGENTS.md` for each
subsystem's invariants and extension points.

## Verification surface

- `test_determinism_two_process.py` — identical decisions across two processes.
- `test_golden_example_equity.py` / `test_golden_regression.py` — frozen
  end-to-end output for the reference strategy / a synthetic strategy.
- `test_all_primitives_parity.py` — the strategy-owned run path driven through a
  backtest venue and a live venue over the same fixture; decisions match until
  the first venue-reconciled fill divergence.
- `test_import_layering.py` — the one-way dependency contract.
- The library's offline path (`Backtester` + `SyntheticDataHandler`) exercises the
  pipeline against synthetic bars — see `docs/quickstart.md`.
