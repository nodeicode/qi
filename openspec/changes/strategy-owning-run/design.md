# Design — StrategyBase owns the run; engine, node pipeline, and Subscriptions deleted

## Context

See `proposal.md` — Why. Today the decision path is `quant/core/engine.py::
TradingEngine.process_strategy(strategy, now, venue)`: it resolves
`quant/data/subscription.py::Subscription` declarations (frozen dataclass of
`instrument`/`datatype`/`cadence` with a canonical `key()` → the
`(venue, symbol, datatype, cadence)` identity), gates due-ness against
`quant/utils/time.py::closed_bar_asof`, gates the venue session, serves bars
from engine-side `_buffers` keyed by `Subscription.key()` through
`quant/venue/base.py::DataSourceProtocol.get_data(subscription, start, end, *,
use_cache, adjustment)`, and records a transcript. The node pipeline lives in
`quant/core/nodes.py` (`NODE_ORDER` = ResolveSubscriptions, DetermineDue,
GateBySession, ServeData, ShapeEvents, Decide, SubmitDecisions, Transcript).
`UnifiedTrader` (`quant/live/trader.py`, 627 LOC) holds one `TradingEngine`
per strategy (`self.engines`), dispatches via a 60 s `_main_loop` heartbeat +
`ThreadPoolExecutor`, and warms engines. `Backtester` (`quant/backtest/
backtester.py`) seeds `BacktestDataHandler` per subscription and calls
`engine.process_strategy` per bar in `_timeline()` order. Live streams append
settled bars into `quant/data/ws/aggregator.py::MemBarsAggregator`'s
per-subscription buffers (growing preallocated `_CAP = 1 << 16` stores, not
capped rings). This change deletes the engine, node pipeline, and
`Subscription` surface, keeps the existing `DataSourceProtocol.get_data`
window-read port (re-keyed from the deleted `Subscription` argument to a
`feed` identifier) over bounded per-feed stores, and re-derives the pipeline
onto a single `StrategyBase` class. There is no separate data-port change —
this change owns the data seam.

## Goals / Non-Goals

**Goals:**
- One `StrategyBase` class (home: `quant.core`) exposing `fetch(now, venue)`
  (publishes settled frames at the strategy's own cadence into a per-strategy
  asyncio pub/sub queue), `decide(data, portfolio) -> list[Order]`, and
  `run(venue, source)` owning the whole pipeline.
- Engine + node pipeline + `Subscription`/`Datatype` surface deleted; the
  data seam stays ONE window-read port `DataSourceProtocol.get_data(feed,
  start, end)` (+ bounded per-feed store); `UnifiedTrader` becomes a thin
  multi-threaded
  caller; the venue executes orders.
- One pipeline preserved: backtest and live execute the same `run`, with
  only the venue (data delivery + session + execution) differing.
- Determinism load-bearing: two-process replay and goldens re-pin on the
  `run` decision record; backtest delivery is a synchronous deterministic
  feed, never real event-loop scheduling.
- Counted set stays 8: primitive 8 re-derived as `strategy`
  (pinned, parity-load-bearing), home `quant.core`.

**Non-Goals:**
- Changing fill simulation / execution semantics inside the venue execution
  clients — `ExecutionClientProtocol.submit(order) -> Fill | None`
  (`quant/venue/base.py`, `BacktestExecutionClient`/`LiveExecutionClient`)
  stays as-is; only the caller changes (from engine to `run`).
- Adding a 9th primitive or new top-level package.
- Changing `quant.config` runtime-config primitive (`ConfigSource`/
  `ConfigSync` backends) — it is decoupled from strategy config fields today
  and stays that way.
- Portfolio/position accounting changes — fills-only state machines are
  untouched; only the read-only injection point moves.

## Current-code inventory (what exists and where it lands)

| Item today | Path (line) | Land |
|---|---|---|
| `TradingEngine.process_strategy(strategy, now, venue)` | `quant/core/engine.py:335` | DELETED → `StrategyBase.run` |
| `TradingEngine.warmup(now, venue)` | `quant/core/engine.py:291` | → `StrategyBase.backfill` (off-path) |
| `TradingEngine.submit_decisions(venue, decisions, *, now, cadence)` | `quant/core/engine.py:513` | → inline in `run` → `venue.execution_client.submit` |
| `TradingEngine.transcript` / `_buffers` / `_last_delivered` | `quant/core/engine.py:107` | → `run` decision record; buffers die |
| `NODE_ORDER` + node bodies + `PipelineNodes` + `Events` | `quant/core/nodes.py` (whole) | DELETED |
| `StrategyProtocol` | `quant/core/protocols.py:27` | → `StrategyBase` surface |
| `DataHandlerProtocol` re-export | `quant/core/protocols.py:7` | → import from `quant.venue.base` |
| `PositionDict` re-export | `quant/core/protocols.py:5` | → import from `quant.utils.positions` |
| `tick_dispatch_ns`/`set_tick_dispatch_ns` | `quant/core/_utils.py:29,34` | → `quant/live/utils.py` |
| `_trim_incomplete_daily_bar` | `quant/core/_utils.py:39` (used `backtest_data_handler.py:159`) | → `quant/data/_times.py` |
| `Subscription`/`Datatype`/`BARS_COLUMNS`/`normalize_bars_frame` | `quant/data/subscription.py` | DELETED; `BARS_COLUMNS`/normalizer re-home to `quant/data/_shapes.py` (new) |
| `DataSourceProtocol.get_data(subscription, …)` | `quant/venue/base.py:37` | stays `get_data`, re-keyed `get_data(feed, start, end, …)` |
| `get_historical_data(ticker, start, end, interval, …)` | `quant/data/data_handler.py:673` | body survives as `fetch`'s cache/REST engine behind the store |
| `MemBarsAggregator` subscription surface (`subscribe`/`seed_subscription`/`append_settled`/`subscription_window`/`_sub_store_key`) | `quant/data/ws/aggregator.py:160-258` | re-key by feed; `append_settled` stays the settled-append core; `subscribe`-on-subscription dies |
| `BarWorker`/`BarSource`/`MinuteBar` | `quant/data/ws/*` | become warm/backfill producers into the per-feed store |
| `reconcile_streams(subscriptions)` / `start_bar_stream` / `stop_streams` | `quant/data/data_handler.py:315,177,351` | basket derives from feed declaration; lifecycle stays |
| `BacktestDataHandler.seed(sub, frame)` / `get_data(sub…)` | `quant/backtest/backtest_data_handler.py:64,79` | `fetch` over pre-seeded per-feed store |
| `Backtester` (`self.engine`, `_prefetch_data`, `_timeline`, `_simulate`) | `quant/backtest/backtester.py:130,169,223,241` | `self.engine` deleted; `_simulate` drives `StrategyBase.run` synchronously |
| `Strategy.subscriptions` ClassVar | `quant/strategies/base.py:45` | → feed/cadence declaration |
| `BaseStrategyConfig.subscriptions/node_bodies/data_adapters` | `quant/utils/strategy_config.py:92,97,100` | DELETED; feed/cadence declaration replaces |
| `ExampleEquityStrategy` (`Subscription(SPY, BARS, "1h")`, MA 10/30, ~0.95 sizing) | `quant/strategies/example_equity/strategy.py` | rewritten to fetch/decide preserving the golden entry sequence |
| `UnifiedTrader` (`self.engines`, `_main_loop` 60 s heartbeat, `process_strategy`, `_warm_up_all`) | `quant/live/trader.py` | thin supervisor: loops + config lifecycle |
| `LiveStrategyProtocol(StrategyProtocol)` | `quant/live/protocols.py:34` | redefined over `StrategyBase` contract |
| `load_strategies` / `declared_subscriptions` | `quant/live/strategy_loader.py` | kept; subscriptions reader → feed declaration |

## Decisions

### D1: One `StrategyBase` class in `quant.core` (strategy primitive)

`quant/core/strategy.py` (proposed module) hosts `StrategyBase`:
`fetch(now, venue)` (data entry), `decide(data, portfolio) -> list[Order]`
(author body), and `run(venue, source)` (pipeline owner). Construction
validates a callable `fetch` + `decide`, a `BaseStrategyConfig`, and a
registered venue id, rejecting with readable errors. The counted-set row for
primitive 8 becomes `strategy | quant.core.StrategyBase | parity-load-bearing
| pinned`; `quant.strategies.base.Strategy` is folded into it (the terminal
`quant.strategies` package keeps its layering; alpha strategies subclass
`StrategyBase`). Alternatives: (a) new top-level `quant.strategy` package —
rejected, adds a package for no layering gain; (b) keep the base only in
`quant.strategies` — rejected, a pinned spine primitive in a terminal alpha
package forces `# layering-ok` on every cross-leaf consumer.

### D2: `fetch`/`decide` pub/sub over a per-strategy asyncio queue

```
fetch(now, venue) ──publishes frame──▶ [asyncio.Queue (per-strategy)] ──await get()──▶ decide(data, portfolio) ──▶ venue.execution_client.submit
     (own cadence cursor)                 (delivery seam: live push / backtest replay)     (author body)                    (final execution)
```

- **Live**: `fetch` owns its cadence entirely — for a bar-aligned strategy
  it awaits the next `bar_close_utc(closed_bar_asof(now, cadence))` boundary,
  or it may follow any other schedule the strategy chooses; it then pulls the
  settled window from the venue's data source
  (`DataSourceProtocol.get_data(feed, start, end)` over the bounded store /
  feed hub) and publishes. `closed_bar_asof` / `bar_close_utc` in
  `quant/utils/time.py` are unchanged and available to strategies that want
  bar alignment — the base never requires it.
- **Backtest**: the deterministic replay feeds the identical settled sequence
  through the SAME queue seam with no real asyncio scheduling interleaving
  (D3).
- `decide` is the single consumer; the author body is pure over (published
  frame, now, venue, strategy state, read-only portfolio); orders go to the
  venue.

### D3: Backtest determinism — synchronous SPSC feed, not an event loop

`Backtester._simulate` (backtester.py:241) replaces
`for ts in self._timeline(): self.engine.process_strategy(...)` with a
synchronous single-producer/single-consumer feed: for each stamp in
`_timeline()`, publish the settled frame for that stamp into the strategy's
queue and drain `decide` within the same task, before any yield that lets the
scheduler reorder tasks. The two-process (`test_determinism_two_process.py`,
via `_replay_runner.py`) and golden (`test_golden_regression.py`) harnesses
re-pin on the resulting `run` decision record, atomically in the same commit
as the re-pointing. Guard: a test asserts `run` consumes exactly the frames
`_timeline()` produces, across two processes.

Alternatives: (a) real event loop with async timers — rejected, task-wake
order could vary and break byte-identity; (b) environment-branching `fetch`
generator — rejected, splits the decision path and violates invariant 1.

### D4: The existing `get_data` port re-keyed by `feed` + bounded per-feed store

The data seam stays the port that already exists —
`DataSourceProtocol.get_data(subscription, start, end, ..., use_cache,
adjustment)` at venue/base.py:37 — keeping its name and window-read
semantics. Only its first argument changes: the `Subscription` object is
deleted with the subscription surface, so the argument becomes a `feed`
identifier — the `(instrument, datatype, cadence)` triple re-keyed as one
stable identity (of which `bars` is the shipped kind). No new port is
introduced: the existing method already performs the lean window read both
environments share (the user confirmed a rename adds churn without behavior
change). `feed` keys the bounded per-feed store (capped ring per feed with
settled-append atomicity, evicting oldest), the persistent cache
(`StockDataCache` re-keyed behind `feed`), and the registry offers
(`data/_registry.py`). `append_settled` in `MemBarsAggregator` stays the
settled-append core; stream paths (`ws/aggregator.py` + `ws/streams/*`)
become warm/backfill producers into the store and never fulfill decision
reads. `ReconcileStreams` derives the basket from the strategy feed
declaration. Rationale: `get_data` is already the window read both
environments share; pure over `(now, venue, store-state)` it keeps
determinism and backtest/live parity. The alternative (adding a
`DataSource.fetch` port name) was tried in the earlier data-port draft and
withdrawn — it changes no behavior; only the key identity changes.

### D5: Session authority — the venue's calendar, enforced in `run`

`Venue.is_open_at` / `allows_entry_at` (venue/base.py, unchanged) remains the
only session authority; cadence choice does not override it — the venue's
`is_daily_cadence` predicate (`quant/utils/time.py:52`, unchanged) still
decides whether a bar represents its whole trading session (daily-or-longer
bars run when closed; intraday bars outside the open market are skipped),
which strategies opt into when their `fetch` uses bar alignment. `StrategyBase.run`
gates each dispatched frame on this authority, regardless of the strategy's
cadence kind. The venue's execution client keeps its independent submission
gate (`LiveExecutionClient._gate_allows`) as defense-in-depth against a
strategy bug.

### D6: Transcript → `run` decision record; warm start = backfill; orphans re-homed

- `TradingEngine.transcript` → a deterministic record produced by
  `StrategyBase.run` (per-frame: ts, due feeds, orders, fills/result).
  `_replay_runner.py`, `test_golden_regression.py`,
  `test_all_primitives_parity.py`, and `test_golden_example_equity.py`
  re-point from `bt.engine.transcript` to the `run` record;
  `GOLDEN_REGENERATE=1` re-freezes fixtures in ONE atomic commit.
- `TradingEngine.warmup` → `StrategyBase.backfill(feed, start, end)` via
  `DataSourceProtocol.get_data(feed, start, end)`, invoked by the thin trader
  at loop start and by `Backtester._prefetch_data` in backtest;
  config-version change
  (ConfigSync → `_apply_config_update`) → strategy re-backfill (invalidation).
- `quant/core/_utils.py` deleted: `tick_dispatch_ns` → `quant/live/utils.py`,
  `_trim_incomplete_daily_bar` → `quant/data/_times.py`.
- `LiveStrategyProtocol` redefined over the `StrategyBase` contract;
  `DataHandlerProtocol`/`PositionDict` re-exports re-pointed.
- `BaseStrategyConfig.subscriptions`/`node_bodies`/`data_adapters` deleted; a
  feed/cadence declaration takes the subscription's place; risk/execution
  fields (+ operator-tunable cadence params) stay.

### D7: Counted set stays 8 — `strategy` re-numbered at primitive 8

`docs/primitives.md`, `AGENTS.md §5`, `docs/architecture.md`, and the parity
test's "every counted primitive" narrative change engine→strategy in ONE
atomic doc/test update. Rationale: the one-pipeline invariant re-derives onto
the strategy, so parity-load-bearing needs a named "decisions" carrier; the
count is documentation-locked; dropping to 7 would silently demote decision
parity out of the counted contract.

## Determinism proof sketch

A strategy run is a pure function of (strategy state, frame stream, venue
effects):

1. **Input closure.** `run` admits only the strategy, the delivered frame
   stream, and the venue; `fetch`'s due-ness is `closed_bar_asof(now,
   cadence)` against the strategy's own cursor with no wall-clock reads
   beyond the supplied `now`, and backtest delivery is the deterministic
   ordered frame union (`_timeline`).
2. **Single consumer.** `decide` is the only consumer; it is pure over
   (frame, now, venue, strategy state, read-only portfolio) with no
   intra-body fetches.
3. **Venue is the only stateful actor.** Fills the venue applies are the sole
   state change; the same (stream, venue) yields the same fills.
4. **Test backing.** Two-process + golden + parity suites re-pin on the `run`
   record; venues stay the only backtest/live divergence.

## Risks / Trade-offs

- [Asyncio queue determinism in backtest] → D3 synchronous SPSC feed;
  harness test pins frame order; goldens re-pin atomically with re-pointing.
- [Thin trader loops sharing one venue portfolio] → venue/execution client
  remains the single writer of fills; `run` injects a `read_only()` snapshot
  per frame; existing venue-level lock kept; concurrency test asserts no
  shared mutable cursor across threads.
- [Strategy-owned cadence risks] → the base must not silently impose
  bar-driven semantics; a strategy that opts into bar alignment uses
  `bar_close_utc(closed_bar_asof(now, cadence))` for its live timer and
  closed bars only (adjusted-bar invariant applies to any bar frames);
  invariant restated as "cadence is the strategy's own; the venue session
  gate still applies; no data reads inside `decide`".
- [Adjusted-bar survival] → `fetch` carries the adjustment surface (default
  "all"); the invariant clause survives verbatim in the specs.
- [Import layering when `quant.core` shrinks] → `_utils.py` functions
  re-homed cleanly (live/utils, data/_times); `test_import_layering.py`
  rules survive, member lists (DISALLOWED_RELS in `test_tz_boundary_gate`,
  pyproject TID251) change with the file moves.
- [Config-reload invalidation gap] → engine `_fingerprint_config` replaced
  by trader `_apply_config_update` → strategy re-backfill on config version
  change.
- [Golden churn when cadence ownership moves] → freeze the golden strategy's
  behavior first (declarative fixtures survive); regenerate fixtures in one
  commit and review the diff.
- [`MemBars` is today a growing store, not a capped ring] → the bounded ring
  with eviction is part of D4 (addressed in tasks 2.x) and is the only
  substantive implementation diff on the data side.

## Migration Plan

1. Data seam: re-key `DataSourceProtocol.get_data` from the `Subscription`
   argument to `feed` + bounded per-feed store; delete
   `Subscription`/`Datatype`; reshape handlers (`BacktestDataHandler`,
   `SyntheticDataHandler`, `AlpacaDataHandler`); convert streams to
   warm/backfill producers; re-key cache/registry behind `feed`.
2. Strategy slice: `StrategyBase` (fetch/decide/run) in `quant.core`; delete
   `engine.py`/`nodes.py`/`protocols.py`'s `StrategyProtocol`; re-home
   `_utils.py` helpers; re-pin goldens atomically with the re-pointing commit.
3. Rewrite `example_equity` to the fetch/decide surface; re-pin its goldens.
4. Rebuild `UnifiedTrader` as the thin multi-threaded caller (drop engines
   dict/heartbeat/dispatch; keep `load_strategies`/venues/config-update
   lifecycle); re-point `Backtester._simulate` at the deterministic `run`
   feed.
5. Sweep docs + tests (README, docs/*, agents/*, AGENTS.md invariants 1/3/
   §4/§5, layout rows; delete node/subscription tests, rewrite
   live-trader/parity/golden/config tests; re-key conformance data suite).
6. Full suite, ruff, ty check clean.
