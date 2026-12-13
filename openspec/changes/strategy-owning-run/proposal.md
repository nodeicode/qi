# Proposal

## Why

Today every decision flows through `quant/core/engine.py::TradingEngine`:
`process_strategy(strategy, now, venue)` resolves the strategy's declared
`quant/data/subscription.py::Subscription` list, gates due cadences, serves
closed bars from engine-side `_buffers`, shapes typed events + the read-only
Portfolio, invokes the author body `decide(events, portfolio)`, submits typed
`Order`s to the venue, and records a transcript. The strategy is a passive
protocol with no say over what data reaches it, when, or at what cadence —
the engine owns that. Two prior draft changes (`strategy-fetch-entry`,
`live-stream-pull`) approached the same insight but kept the engine as the
mediator. This change deletes the engine, the node pipeline, and the
Subscription surface outright and folds the pipeline into ONE self-driving
`StrategyBase` class: `fetch` publishes the data the strategy needs at its OWN
cadence into a per-strategy asyncio pub/sub queue; `decide` consumes and
returns typed `Order`s; `run` owns the loop, session gate, and submission.
`UnifiedTrader` becomes a thin multi-threaded caller of strategy loops and
final order execution moves to the Venue. The data seam —
`DataSourceProtocol.get_data` re-keyed from the deleted `Subscription`
argument to a `feed` identifier, over a bounded per-feed store — is now
part of THIS change; there is no separate data-port spec.

## What Changes

- **BREAKING — `StrategyBase` replaces the protocol+engine pair.**
  `quant/core/engine.py` (`TradingEngine`, `process_strategy`, `warmup`,
  `submit_decisions`, transcript) and `quant/core/nodes.py` (the whole node
  pipeline: `NODE_ORDER`, `Events`, typed frames, `PipelineNodes`) are
  deleted. `quant/core/protocols.py`'s `StrategyProtocol` is replaced by the
  `StrategyBase` surface (one class, callable `fetch` + `decide`,
  construction-time validation of the declarative protocol). One class in
  `quant.core` (strategy primitive, pinned).
- **BREAKING — `fetch`/`decide` are a pub/sub pair over an asyncio queue.**
  `fetch(now, venue)` publishes settled frames at the strategy's OWN cadence
  (live: `bar_close_utc(closed_bar_asof(now, cadence))`-aligned, any data
  shape — bars, sentiment, account snapshot), piped through a per-strategy
  `asyncio.Queue` into `decide(data, portfolio) -> list[Order]`.
- **BREAKING — Subscriptions and the subscription-serving seam deleted.**
  `quant/data/subscription.py` (`Subscription`, `Datatype`,
  `normalize_bars_frame`'s home, the `(instrument, datatype, cadence)` key)
  is removed. Every buffer/store keyed by `Subscription.key()` (engine
  `_buffers`, `BacktestDataHandler._buffers`, `MemBarsAggregator` subscription
  surface, `data/_registry` offers) re-keys behind `feed`.
- **BREAKING — the `get_data` port re-keys from `Subscription` to `feed`.**
  `DataSourceProtocol.get_data` (`quant/venue/base.py`) keeps its name and
  its window-read semantics — it already IS the one window read over the
  in-memory store both environments share — and only its first argument
  changes from the deleted `Subscription` object to a `feed` identifier
  (the `(instrument, datatype, cadence)` triple re-keyed as one stable
  identity, of which `bars` is the shipped kind). `MemBarsAggregator`
  becomes the bounded per-feed store; `ws/aggregator.py` subscription
  methods (`subscribe`, `seed_subscription`, `append_settled`,
  `subscription_window`) re-key by feed; stream paths become
  warm/backfill producers only.
- **BREAKING — `UnifiedTrader` becomes a thin multi-threaded caller.**
  `quant/live/trader.py` drops `self.engines`, `process_strategy`
  delegation, `_process_strategy_timed`/`_dispatch_strategies`,
  `_warm_up_all`, and the per-minute `_main_loop` heartbeat; it keeps
  `load_strategies`, venue construction/reuse, config-update lifecycle, and
  stream reconcile, and spawns/supervises one `StrategyBase.run` loop per
  strategy (ThreadPoolExecutor fan-out, no shared cursor across threads).
  Final order execution is `venue.execution_client.submit` inside `run`.
- **Cadence is strategy-owned.** The strategy's `fetch` decides when and
  what it publishes — bar-aligned delivery (`closed_bar_asof(now, cadence)`
  against the strategy's own cursor, `quant/utils/time.py`, unchanged) is
  one option the strategy chooses, not a mandate; a time-of-day mark, event,
  or any other schedule is equally valid. Empty stream = not due. The venue
  session calendar stays the only session authority (`is_open_at`),
  enforced in `run`; no intra-body data fetches inside the decision path.
- **One pipeline preserved.** Backtest and live both execute the same
  `StrategyBase.run`; only the venue (data delivery + session + execution)
  differs. Determinism stays load-bearing: two-process replay and goldens
  re-pin on the `run` decision record; backtest delivery is a synchronous
  deterministic feed (no event-loop interleaving).
- **Counted set stays 8; primitive 8 becomes `strategy`.**
  `docs/primitives.md`, `AGENTS.md §5`, `docs/architecture.md`, and the
  parity test mirror the change.
- **`BaseStrategyConfig` sheds engine declarations.** `subscriptions`,
  `node_bodies`, `data_adapters` are deleted; a feed/cadence declaration
  (consumed by `fetch`) takes their place; risk/execution fields and
  operator-tunable cadence params stay.

## Capabilities

### New Capabilities

None — this reshapes existing capabilities.

### Modified Capabilities

- `strategy-sdk`: 'Strategy execution protocol' and 'Config validation'
  change — the protocol becomes the `StrategyBase` surface (`fetch`/`decide`/
  `run`, construction-time validation), and `BaseStrategyConfig` loses
  `subscriptions`/`node_bodies`/`data_adapters` for a feed/cadence
  declaration.
- `strategy-authoring`: 'Declarative strategy surface' changes — a strategy
  is `fetch` + `decide` (+ inherited `run`); declarations resolve against
  feeds/config; the subscription-serving surface and 'Strategy declares node
  overrides' are gone.
- `decision-engine`: re-derived as the strategy-owned run surface — every
  requirement touching `process_strategy`, node topology, `_buffers`, engine
  transcript, or engine warmup is replaced by `StrategyBase.run` semantics;
  'Node pipeline with pinned topology' and 'Custom scheduling node body' are
  removed.
- `data-access`: the data port `DataSourceProtocol.get_data` re-keys its
  first argument from `Subscription` to `feed` (staying a window read over a
  bounded per-feed settled-bar store); `Subscription`/`Datatype` and 'Live
  subscription streaming to buffers' are removed; the adjusted-bar fast
  path (MemBars) re-keys behind `feed`.
- `live-trading`: the trader is re-scoped from "thin venue orchestrator over
  the engine" to "thin multi-threaded caller of self-driving strategy loops";
  heartbeat/per-minute pacing and engine instances deleted.
- `venue`: strengthened as the final order-execution authority and the
  session-gate authority driving `run`; its data-source seam stays
  `DataSourceProtocol.get_data`, re-keyed by `feed`.
- `backtesting`: 'Driver loop' and 'Reproducibility' re-bound to
  `StrategyBase.run` driven as the deterministic producer over `_timeline()`;
  transcript re-pinned on the `run` record.
- `observability`: span producers re-homed from engine to `StrategyBase.run`/
  venue; `FETCH` span and `emit_to_process_ms` observations added; key set
  stable.
- `quant-boundary`: 'quant.core._utils stays private to core' is removed —
  `quant/core/_utils.py` is deleted and its helpers re-homed to
  `quant/live/utils.py` / `quant/data/_times.py`; the `quant.utils` leaf
  rule and AST-enforced layering test survive.

## Impact

- `quant/src/quant/core/` — `engine.py`/`nodes.py` deleted; `protocols.py`
  reshaped to the `StrategyBase` surface; `_utils.py` re-homed
  (`tick_dispatch_ns` → `quant/live/utils.py`, `_trim_incomplete_daily_bar` →
  `quant/data/_times.py`).
- `quant/src/quant/strategies/` — `StrategyBase` example rewritten to
  fetch/decide; the terminal-leaf layering of `quant.strategies` stays.
- `quant/src/quant/live/trader.py` — ~300 LOC removed (engines dict,
  heartbeat, dispatch, warmup glue); thin loop supervisor remains;
  `live/protocols.py::LiveStrategyProtocol` redefined over the `StrategyBase`
  contract.
- `quant/src/quant/backtest/backtester.py` — `self.engine` deleted;
  `_simulate` feeds the same seam over `_timeline()`; the `run` decision
  record replaces `engine.transcript`.
- `quant/src/quant/data/` — `subscription.py` deleted; handlers
  (`AlpacaDataHandler`, `BacktestDataHandler`, `SyntheticDataHandler`) reshape
  to `fetch`; `MemBarsAggregator` keyed by feed with bounded rings; streams →
  warm/backfill producers.
- `quant/src/quant/venue/base.py` — `DataSourceProtocol.get_data` re-keys
  its first argument from `Subscription` to `feed`; execution client seam
  unchanged.
- `quant/src/quant/config` / `quant/src/quant/utils/strategy_config.py` —
  declarative field deletions; cadence params retained.
- Tests — node-topology/override and subscription-shape tests deleted;
  golden/determinism/parity/live-trader/config tests re-pinned; conformance
  data suite re-keyed to the `fetch` port.
- Docs — README, `docs/primitives.md`, `docs/architecture.md`, `docs/
  quickstart.md`, `docs/extensibility.md`, `docs/deployment.md`, `docs/
  evaluation-methodology.md`, `docs/whitepaper-backtest-live-drift.md`,
  `docs/roadmap.md`, `agents/*` (decision-engine → strategy-run, live-trading,
  strategy-sdk, data-access, venue, observability, portfolio), AGENTS.md
  invariants 1/3/§4/§5 + layout.
