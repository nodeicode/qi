# Tasks

This change is self-contained: it owns the data seam
(`DataSourceProtocol.get_data` re-keyed from `Subscription` to `feed` +
bounded per-feed store) AND the strategy slice (engine + node pipeline
deleted, `StrategyBase.fetch/decide/run`), the thin `UnifiedTrader`, the
backtest producer re-point, goldens, conformance, docs, and tests. Work
top-down per group; land the data seam first (everything above it consumes
the re-keyed port).

## 1. Data seam — provider port and bounded per-feed store

- [x] 1.1 Re-key `quant/venue/base.py::DataSourceProtocol.get_data`'s first
      argument from `Subscription` to `feed`: keep the method name and its
      window-read semantics (`get_data(feed, start, end, ...)` — it already
      IS the lean window read over the in-memory store both environments
      share); delete the `get_data(subscription, ...)` spelling only because
      the `Subscription` type is deleted. Do NOT introduce a new port name.
      Verify: `rg "get_data\(" quant/src/quant/venue quant/src/quant/data
      quant/src/quant/backtest` shows only `get_data(feed, ...)`/`get_data(
      ticker, legacy...)` call sites with no `Subscription` argument
      (legacy `get_historical_data(ticker, ...)` body may stay as the
      cache/REST engine); `ty check` resolves the port with no `Any`.
- [x] 1.2 Delete `quant/data/subscription.py` (`Subscription`, `Datatype`,
      `normalize_bars_frame`, the `(instrument, datatype, cadence)` key
      surface); re-home the canonical `BARS_COLUMNS` shape and
      `normalize_bars_frame` into `quant/data/_shapes.py` (new leaf).
      Verify: `rg "Subscription|Datatype" quant/src` returns only feed/`bars`
      terminology; strategies import only the shape helpers.
- [x] 1.3 Re-key handlers in place: `BacktestDataHandler`
      (quant/backtest/backtest_data_handler.py — `_buffers` → seeded per-feed
      store), `SyntheticDataHandler` (quant/data/synthetic_data_handler.py),
      and `AlpacaDataHandler` (quant/data/data_handler.py — `get_data` stays
      the thin `get_data(feed, ...)` window read; `get_historical_data`
      (cache/REST engine) survives as the body behind the store).
      Verify: each handler accepts a `feed` first argument; a unit test
      resolves the same `(feed, start, end)` window on all three and asserts
      identical `BARS_COLUMNS` shape + naive-UTC index.
- [x] 1.4 Implement the bounded per-feed ring: `MemBarsAggregator`
      (quant/data/ws/aggregator.py) keyed by `feed`, capped per feed (oldest
      evicted — replaces the growing `_CAP = 1 << 16` preallocation),
      settled-bar atomic append (keep `append_settled` as the append core);
      re-key `seed_subscription`/`subscription_window`/`_sub_store_key` by
      feed; delete the `subscribe(subscription)` reservation surface.
      Verify: memory-bounds test asserts a feed at capacity evicts oldest
      bars and reads stay a contiguous settled window; an in-progress append
      is never observed partial.
- [x] 1.5 Convert stream paths to warm/backfill producers: `ws/aggregator.py`
      + `ws/streams/*` push settled bars into the per-feed store only
      (`BarWorker`/`BarSource`/`MinuteBar` as producers), never fulfilling
      decision reads; basket alignment (`reconcile_streams` at
      data_handler.py:315) derives from the strategy feed declaration instead
      of subscriptions; `stop_streams` idempotency kept.
      Verify: the streaming-to-buffers test is rewritten as
      producers→store→`get_data(feed, ...)`; no per-tick network call in
      live; an unchanged basket is a no-op.
- [x] 1.6 Re-key the persistent cache and registry behind `feed`:
      `quant/data/cache/*` (`StockDataCache`), `data/_registry.py`
      (`register_datasource`/`find_sources` offers, `get_datasource`).
      Verify: persistent-cache and registry scenario tests run under `feed`
      keying; a store miss logs and falls back to cache/REST without a
      fabricated bar.
- [x] 1.7 Seed/edge semantics per feed (pre-open backfill via
      `DataSourceProtocol.get_data(feed, ...)`, edge-wait, `seed_end =
      end_dt + cadence`) and the exact-bytes/memory-safety guarantees from
      the data-access delta.
      Verify: repeat-call byte-identity (the window read pure over
      store-state); concurrent-push independence test; pre-open seed test
      passes.

## 2. StrategyBase surface (quant.core)

- [x] 2.1 Introduce `StrategyBase` at `quant/core/strategy.py` (proposed
      home): `fetch(now, venue)` data entry, `decide(data, portfolio) ->
      list[Order]` author body, and `run(venue, source)` that owns the whole
      pipeline — consume settled frames from the per-strategy asyncio queue,
      gate by the venue session (`venue.is_open_at` + `is_daily_cadence`),
      `fetch`→`decide`, submit typed `Order`s to
      `venue.execution_client.submit`, and append the deterministic decision
      record.
      Verify: a unit test constructs a minimal strategy subclass, drives
      `run` with a scripted frame feed, and asserts frame order, session
      gating, and submitted orders.
- [x] 2.2 Construction-time validation on `StrategyBase`: reject a strategy
      missing `fetch` or `decide` or with unresolvable declarations (naming
      what is missing); validate `config` is a `BaseStrategyConfig` and the
      venue id is registered.
      Verify: `test_declarative_strategy.py` (absorbed) asserts the four
      protocol scenarios (missing method, valid strategy, declarative
      resolves, legacy 3-method rejected).
- [x] 2.3 Implement the pub/sub queue seam: `fetch` publishes frames into an
      asyncio queue at the strategy's own cadence
      (`bar_close_utc(closed_bar_asof(now, cadence))`-aligned); `decide`
      consumes via `await queue.get()`. In backtest the seam is fed
      synchronously (see 4.2) — no event-loop interleaving.
      Verify: a unit test drives a strategy whose `fetch` publishes two
      frames on one due run and asserts two `decide` calls and two record
      entries for that run.
- [x] 2.4 Fold `quant/strategies/base.py::Strategy` into `StrategyBase`
      (terminal `quant.strategies` keeps its layering; alpha strategies
      subclass `StrategyBase`); delete `Strategy.subscriptions`.
      Verify: `rg "subscriptions" quant/src/quant/strategies
      quant/src/quant/core` returns only feed declarations; import-layering
      test still passes.

## 3. Delete the engine, node pipeline, and Subscription consumers

- [x] 3.1 Delete `quant/core/engine.py` (`TradingEngine`, `process_strategy`,
      `warmup`, `submit_decisions`, transcript, `_buffers`,
      `_fingerprint_config`) and `quant/core/nodes.py` (`NODE_ORDER`, `Events`,
      all node bodies, typed frames, `PipelineNodes`, `SchedulingRule`,
      `DataAdapter`).
      Verify: `rg "TradingEngine|process_strategy|NODE_ORDER|ServeData|
      ResolveSubscriptions" quant/src` returns no decision-path use; the
      node-topology/override tests are removed in the same commit.
- [x] 3.2 Delete `StrategyProtocol` from `quant/core/protocols.py` and the
      engine; re-point `DataHandlerProtocol` → `quant.venue.base`,
      `PositionDict` → `quant.utils.positions`.
      Verify: repo grep finds no import of `StrategyProtocol` from
      `quant.core` outside the `StrategyBase` surface.
- [x] 3.3 Re-home `quant/core/_utils.py`: `tick_dispatch_ns`/
      `set_tick_dispatch_ns` → `quant/live/utils.py`; `_trim_incomplete_daily_bar`
      → `quant/data/_times.py`.
      Verify: `test_import_layering.py` passes; `test_tz_boundary_gate.py`
      DISALLOWED_RELS rows for deleted core files removed.
- [x] 3.4 Delete `BaseStrategyConfig.subscriptions`, `node_bodies`,
      `data_adapters` (quant/utils/strategy_config.py) and their validation
      rows; add the feed/cadence declaration consumed by `fetch`; keep
      risk/execution fields and operator-tunable cadence params.
      Verify: `test_strategy_config.py` updated runs green; grep finds no
      `node_bodies`/`data_adapters` outside removed tests.
- [x] 3.5 Redefine `LiveStrategyProtocol` (quant/live/protocols.py) over the
      `StrategyBase` contract (fetch/decide/run + stamped name/env/
      client_name/config); update `live/strategy_loader.py`
      (`declared_subscriptions` → feed declaration, keep `load_strategies`
      lifecycle).
      Verify: `test_strategy_loader.py` and `test_trader_resolver.py` updated
      pass.

## 4. Thin multi-threaded UnifiedTrader

- [x] 4.1 Rebuild `quant/live/trader.py` as a thin supervisor: drop
      `self.engines` (init, config-update add/remove), `process_strategy`
      delegation, `_process_strategy_timed`/`_dispatch_strategies`,
      `_warm_up_all`, and the 60 s `_main_loop` heartbeat; keep
      `load_strategies`, `_build_venues` (one venue per id, reuse on config
      update), `_apply_config_update` lifecycle, stream reconcile.
      Verify: `test_trader_core.py` rewritten — asserts no `self.engines` and
      no shared per-minute heartbeat; config-update tests assert loops
      add/remove without restarting others.
- [x] 4.2 Spawn one self-driving loop per strategy (`StrategyBase.run`) and
      fan out across the existing `ThreadPoolExecutor` (one synchronous
      deterministic unit per strategy; producers never run `decide`; no shared
      cursor/mutable stream across threads; only bounded per-feed stores
      shared).
      Verify: a concurrency test drives N strategies on one venue and asserts
      no shared mutable cursor across threads; live e2e/broker-parity tests
      show an order reaching the broker via the venue.
- [x] 4.3 Start each loop with `StrategyBase.backfill` (warm start = backfill
      via `DataSourceProtocol.get_data(feed, ...)`); invalidate backfilled
      spans on config-version
      change (`_apply_config_update`).
      Verify: `test_apply_config_update` invalidation test passes; monitor
      `WARMUP_TOTAL` span producer re-homed to `backfill`.
- [x] 4.4 Monitor wiring: replace the trader heartbeat span with
      strategy-set cadence-lag/store-bounds series; emit `FETCH`/`DECIDE`
      spans from `run` (see observability delta); `test_monitor_emit` and
      `test_trader_run_emits_heartbeat` rewritten accordingly.

## 5. Backtester producer re-point + record

- [x] 5.1 Remove `self.engine` from `quant/backtest/backtester.py` (init,
      `_simulate` wiring); keep `_prefetch_data` (seeds the per-feed store via
      `fetch`), `_timeline()` (deterministic closed-bar union), and
      `_build_execution_client()` (fills ledger stays with
      `BacktestExecutionClient`).
      Verify: `Backtester` constructs without `TradingEngine`;
      `test_deps.py` no longer imports `quant.core.engine`.
- [x] 5.2 Rewrite `_simulate()` as the synchronous producer driving
      `StrategyBase.run`: for each stamp in `_timeline()`, publish the frame
      into the strategy's queue and drain `decide` within the same task (no
      real asyncio interleaving); wire the venue data source + execution
      client as today.
      Verify: a determinism test feeds the same fixture in two processes and
      asserts `run` consumes identical frame order with byte-identical
      records.
- [x] 5.3 The `run` decision record replaces `engine.transcript` everywhere
      it is read (`_replay_runner.py`, `test_golden_regression.py`,
      `test_golden_example_equity.py`, parity test).
      Verify: `GOLDEN_REGENERATE=1` re-freezes `golden_equity_daily.json`,
      `example_equity_all_primitives_golden.json`, and example_equity goldens
      in one atomic commit; reviewed diff shows the entry sequence unchanged.

## 6. Determinism, parity, conformance

- [x] 6.1 Re-pin `test_determinism_two_process.py` and
      `test_golden_regression.py` on the `run` decision record, atomically in
      the same commit as the re-pointing.
      Verify: `uv run test -m backtest` runs green with byte-identical
      two-process and golden outputs.
- [x] 6.2 Re-express `test_all_primitives_parity.py` as one
      `StrategyBase.run` driven through the backtest venue and a live venue
      (offline synthetic fixture); keep the dual-path framing so a forced
      divergence is attributable to venue fills, not the pipeline; freeze to
      the golden artifact.
      Verify: `uv run test -m backtest -k parity` passes; the parity narrative
      names primitive 8 as `strategy`.
- [x] 6.3 Re-key `quant/tests/extensions/test_conformance_data.py` to the
      `DataSourceProtocol.get_data(feed, start, end)` port contract
      (backtest + live roots); venue conformance gains the order-execution
      contract (submit → Fill into the Portfolio).
      Verify: conformance suite passes on both roots; a deliberately
      mis-handling custom source fails loudly.
- [x] 6.4 Update `test_import_layering.py` member lists and pyproject TID251
      banned-api entries for the file moves (`core/_utils` → live/utils +
      data/_times; `quant.core.protocols` surface change).
      Verify: `uv run test -m unit -k import_layering` and `uv run ruff check
      .` pass.

## 7. Repo-wide docs update (AFTER goldens/parity/determinism)

Per definition of done: docs catch up only after the `run`-path goldens,
parity, determinism, and conformance are green (groups 5–6) and the engine/
subscription code is deleted (groups 2–3), so every documented example
reflects the real delivered behavior.

- [x] 7.1 Rewrite `agents/decision-engine.md` as the strategy-run doc
      (StrategyBase.fetch/decide/run, decision record, session gate,
      backfill-warm); update `agents/strategy-sdk.md`, `agents/live-trading.md`
      (thin multi-threaded caller), `agents/data-access.md` (get_data re-keyed
      by feed), `agents/venue.md` (order-authority), `agents/observability.md`
      (FETCH/emit_to_process spans), `agents/portfolio.md` (read-only
      injection via run).
      Verify: every doc link resolves; documented recipe commands run as
      written.
- [x] 7.2 Update `README.md` (drop the `INTERVAL`/`MANAGE_INTERVAL` config
      snippet — it currently fails since those fields were already removed;
      one-pipeline wording), `docs/architecture.md` (one-pipeline diagram →
      StrategyBase.run), `docs/primitives.md` (primitive 8 = strategy),
      `docs/quickstart.md`, `docs/extensibility.md` (strategy/data-source/
      venue/seam recipes), `docs/deployment.md` (UnifiedTrader snippet),
      `docs/evaluation-methodology.md`, `docs/whitepaper-backtest-live-
      drift.md` (one StrategyBase.run in both worlds), `docs/roadmap.md`
      (engine deleted, not demoted; cadence strategy-owned, not bar-driven),
      AGENTS.md (invariants 1/3/§4/§5, layout rows — restate invariant 3 as
      strategy-owned cadence, not engine bar-gating), and the in-repo
      `quant/src/quant/core/README.md` and
      `quant/src/quant/strategies/README.md` (both currently describe the
      TradingEngine/subscription surface).
      Verify: `rg "TradingEngine|process_strategy|Subscription" README.md
      docs/ agents/ AGENTS.md quant/src/quant/core/README.md
      quant/src/quant/strategies/README.md` finds only migration/removal
      notes after the sweep.

## 8. Test sweep

- [x] 8.1 Delete obsolete tests: `test_node_topology.py`,
      `test_node_overrides.py`, `test_subscription_shape.py`; rewrite
      `test_cadence_gate.py` (gate semantics on `run` + venue),
      `test_fill_clock.py` cadence provenance, live-trader tests,
      `test_strategy_config.py`, `test_strategy_sdk_example.py`.
      Verify: `uv run test` runs the one suite with the rewritten corpus;
      `-m unit`/`-m data`/`-m backtest`/`-m live` scopes still map cleanly.

## 9. Full-suite verification

- [x] 9.1 Run the full suite, lint, format, and type check on the
      `StrategyBase` path.
      Verify: `uv run test`, `uv run ruff check .`, `uv run ruff format .`,
      and `uv run ty check` all pass.

## Workflow follow-up

- Verify the archived specs are internally consistent post-merge (no
  `TradingEngine`/`Subscription`/`Datatype`/node-pipeline references remain
  in `decision-engine`, `strategy-sdk`, `strategy-authoring`, `live-trading`,
  `venue`, `data-access`, `backtesting`, `observability`), and that the
  counted-set row for primitive 8 (`strategy`) is mirrored in
  `docs/primitives.md`, `AGENTS.md §5`, `docs/architecture.md`, and the
  parity test.
- After the repo-wide docs step (group 7) lands, re-run the golden/parity/
  determinism/CI verification one final time (group 9) so the documented
  examples and the frozen outputs are in the same commit.
