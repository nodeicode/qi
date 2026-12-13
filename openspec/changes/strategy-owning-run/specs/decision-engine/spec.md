# Spec Delta

## MODIFIED Requirements

### Requirement: Decision transcript

`StrategyBase.run` MUST record a deterministic decision record of the fed
frame stream, the author body's decisions, and the venue's effects (orders
submitted, fills reported), so replay of (strategy state, frame stream,
venue effects) reproduces identical decisions.

#### Scenario: Transcript replays identically
GIVEN the recorded decision record of a run
WHEN it is replayed with the same strategy and venue
THEN decisions reproduce byte-identically

#### Scenario: Golden suite re-pinned on the transcript
GIVEN the `StrategyBase` run path
WHEN `quant/tests/backtest/_replay_runner.py`, `test_determinism_two_process.py`, and `test_golden_regression.py` run
THEN they replay the run record of the transformed path and pass (no legacy engine branch is pinned)

### Requirement: End-to-end parity proof (declarative capstone)

The change MUST ship an end-to-end parity test that drives the **same
rewritten reference strategy** (`example_equity`, from `strategy-authoring`
`Reference strategy`) through the backtest venue AND a live venue (offline,
same deterministic synthetic fixture) via the one `StrategyBase.run` path,
asserting: each venue's path is deterministic across reruns; both venues run
the same strategy body and trade; and the recorded decisions are identical
**until the first venue-reconciled divergence** (a fill priced by the venue
feed). Because the author body sizes and evaluates risk against the injected
read-only Portfolio, once fills price differently the Portfolio — and thus
later decisions — legitimately diverge; the divergence is therefore
attributable to the venue's fills, never to a difference in the run path.
This MUST upgrade `quant/tests/backtest/test_all_primitives_parity.py` from
the engine path (`TradingEngine.process_strategy`) to the `StrategyBase.run`
path driven through both venues, and freeze the reference strategy's output
to a golden artifact a fresh run reproduces exactly.

#### Scenario: Same declarative strategy through both venues
GIVEN one rewritten `example_equity` and the same synthetic fixture
WHEN it runs through the backtest venue and through a live venue
THEN both run the same `StrategyBase.run`, both record decision records and trade, and the decisions match for every tick before the first venue-reconciled fill diverges

#### Scenario: Each venue path is deterministic
GIVEN the live path (and the backtest path)
WHEN it runs twice over the same fixture
THEN the recorded decision record and portfolio metrics reproduce byte-identically

#### Scenario: Golden artifact reproduces exactly
GIVEN the frozen parity golden artifact
WHEN the parity test runs again on the same fixture
THEN the backtest decision sequence and portfolio metrics reproduce exactly

#### Scenario: Parity failure points at a seam, not a decision
GIVEN a divergence between the two venues in the parity test
WHEN it is inspected
THEN the divergence is attributable to the venue execution client (fill simulation vs real order flow) feeding the read-only portfolio — never to a difference in the shared run path

### Requirement: One deterministic decision entry point

All trading decisions MUST flow through `StrategyBase.run(venue, source)` —
the strategy-owned loop that replaces `process_strategy`. `run` owns the
entry: on each settled frame consumed from the strategy's queue it calls the
strategy's `fetch`/data entry, gates by the venue session, calls
`decide(data, portfolio)`, submits returned typed `Order`s to the venue's
execution client, and appends the decision record. In live, frames are
delivered through the strategy's asyncio pub/sub queue at the strategy's own
cadence; in backtest, a deterministic replay delivers the identical settled
sequence through the same seam (never real asyncio scheduling interleaving).
Backtest and live MUST invoke the same `run` over the same settled frames;
the venue (data delivery + execution) is the only divergence.

#### Scenario: Backtest and live drive the same function
GIVEN a backtest run and a live run of the same strategy
WHEN each settled frame is delivered
THEN both invoke the same `StrategyBase.run` path over the same settled data, and any divergence between simulated and live outcomes is attributable only to the venue

#### Scenario: Deterministic rerun
GIVEN the same strategy, declarations, and frame stream
WHEN processed twice in different processes
THEN the recorded decision sequences (entries, exits, sizes, orders) are identical

## RENAMED Requirements

### Requirement: Bar-driven scheduling
FROM: Bar-driven scheduling
TO: Strategy-owned cadence

Cadence is strategy-owned: the strategy's `fetch` decides when and what it
publishes — whether to align delivery to closed bars (`closed_bar_asof(now,
cadence)` against the strategy's own cursor), to a time-of-day mark, an
event, or any other schedule the strategy chooses. Bar-driven delivery is a
choice the strategy makes in `fetch`, NOT a mandate: unless `fetch` selects
bar alignment, the run path MUST NOT impose closed-bar semantics on the
strategy. Whatever the cadence, an empty publish means not due and is a
no-op. The venue's session calendar (`is_open_at` / forced-close from
`quant/venue/base.py`) gates each dispatched run: the strategy never runs
when the venue says the market is closed, and the venue's forced-close
bounds exits. `INTERVAL`/`MANAGE_INTERVAL` config gates,
`executor.should_run` / `record_run` / `data_end_dt` /
`get_precomputed_signal`, and the engine's embedded phasing MUST be deleted;
no data fetches inside the decision path — the strategy's `fetch` is the
sole source of cadence and data, driven by the engine-supplied `now`.

#### Scenario: Manage-only bar skips signal work
GIVEN a manage-cadence frame delivered to a strategy with open positions
WHEN `run` dispatches it
THEN `decide` evaluates the portfolio positions against the manage frame only and no signal-cadence data is fetched or served

#### Scenario: Closed session gates the run
GIVEN a delivery outside the venue's session calendar (or at forced-close)
WHEN `run` would dispatch it
THEN the body does not run new entries and exits are bounded by the venue's forced-close

#### Scenario: Signal bar runs full pipeline
GIVEN a signal that the strategy's `fetch` delivered on its own cadence
WHEN `run` dispatches it
THEN the author body runs `decide` over that frame, and its decisions are recorded and submitted

### Requirement: Adjusted-bar invariant

Decision frames MUST be built from adjusted bars only in both environments,
delivered through the `fetch` seam. Raw-close pricing MUST be confined to
backtest-only execution (tradable-space exits) and MUST NOT be readable by
the author body on the live path.

#### Scenario: Raw close not available to decisions
GIVEN the live path
WHEN the author body reads a decision frame
THEN no raw-close column is present or readable

#### Scenario: Backtest prices exits in tradable space
GIVEN a backtest run with `Raw_Close` attached to frames
WHEN fills are simulated
THEN execution is priced on the raw close while the author body runs on adjusted bars

### Requirement: Entry gating and sizing

The run path MUST NOT own entry gating or sizing. Entry gating and sizing live
inside the author body `decide`: the strategy computes its target quantity
and gate from instrument contract facts plus the injected read-only Portfolio
(equity, available margin, open exposure), returning a target expressed as a
typed `Order`. No engine- or registry-owned sizing remains on the run path
(`SIZING_STRATEGIES`/`size_for_signal`/`size_for_asset` and their call
sites are removed).

#### Scenario: Entry outside gate window blocked
GIVEN an entry the author body evaluates outside its own gate
WHEN processed
THEN no order is produced for that instrument (the body's own gate runs — no run-side gate is consulted)

#### Scenario: Author owns the gate
GIVEN the author body runs on a due frame
WHEN it evaluates an entry
THEN the gate decision is the body's own expression over typed data and account state

#### Scenario: No sizing registry on the path
GIVEN an entry decision
WHEN a quantity is produced
THEN it comes from the author body's sizing over instrument facts + the Portfolio, and `size_for_signal`/`SIZING_STRATEGIES` are absent from `quant/core/`

#### Scenario: Canonical position request
GIVEN an order produced by the author body
WHEN it is submitted
THEN it follows the canonical typed-`Order` schema (`quant/order.py`) shared with execution and portfolio — no `build_position_dict` request schema is emitted

### Requirement: Fixed-size position and manage contracts

The run path MUST call a single author body (`decide(data, portfolio)`) with
stable contracts over typed data: manage steps consume only closed data of
the declared cadence delivered by `fetch` and the author evaluates the
portfolio's existing open positions for exits — returning (since decisions
are orders only) an opposite-side `Order` at the author-chosen quantity,
never a separate exit type. The author reads the framework risk fields
(`STOP_LOSS_PERCENT`/`TAKE_PROFIT_PERCENT`/`MAX_HOLDING_MINUTES`/
`USE_TRAIL_LOSS`) from its config to drive those exits, features are the
author's own computation, CLOSED positions (`quant/portfolio/*`
`PositionState`) are never managed, and a pre-fill bar never triggers an
exit. Author body errors MUST fail that run loudly (logged + monitored), not
silently.

#### Scenario: Manage receives injected indicators
GIVEN a strategy whose manage cadence is due
WHEN the manage step is invoked
THEN the passed data contains the closed frames of that cadence delivered by `fetch` and the portfolio holds the open positions — the author computes its own features and evaluates exits, `evaluate_manage_exit` is gone

#### Scenario: Strategy error is loud and contained
GIVEN the author body raises during processing
WHEN `run` processes a frame
THEN the error is logged and surfaced through telemetry, and unrelated strategies continue

#### Scenario: Closed position not managed
GIVEN a position whose state machine is CLOSED
WHEN the manage step runs
THEN it is skipped

#### Scenario: Manage exit requires the fill to be dated
GIVEN a backtest position whose fill time is after the manage frame end
WHEN managed
THEN no exit fires before the fill is dated

### Requirement: Signal cache and warm start

Warm start MUST be backfill: `warmup`/`backfill` prefetches the strategy's
fetch spans off the decision path through the data port
(`DataSourceProtocol.get_data(feed, start, end, ...)`) so
the first due run serves bars from the backfilled per-feed store, and cache
invalidation MUST occur on config change so post-reload decisions never mix
pre/post-change state. No engine-side per-subscription buffer (`_signal_cache`
/ `self._buffers`) remains on the run path.

#### Scenario: Warm startup
GIVEN a strategy constructed before market open
WHEN backfill runs with `now`
THEN the strategy's fetch spans are backfilled through the provider (off the decision path, no monitor events) so the first due run serves bars from the backfilled store

#### Scenario: Config change invalidates cache
GIVEN a config update that changes a strategy's parameters
WHEN the update is applied
THEN the strategy's backfilled spans are invalidated and next decisions use the new config

### Requirement: Parity telemetry neutrality

The run path MUST accept an optional emit hook and MUST behave identically
without one. All run timing MUST use the shared span primitive so backtest and
live report comparable numbers.

#### Scenario: Backtest runs without monitor
GIVEN no emit hook is provided
WHEN the run path executes in backtest
THEN it produces identical decisions and emits nothing

#### Scenario: Spans recorded with hook
GIVEN an emit hook is wired
WHEN the run path executes
THEN fetch/decide/submission spans are recorded through the shared telemetry primitive

### Requirement: Author-body observability

The `StrategyBase` run path MUST keep the telemetry neutrality contract: it
runs identically with or without an emit hook. The span set MUST cover the
strategy-owned path — a per-run `FETCH` span around the strategy's fetch
entry and a per-run `DECIDE` span around the author body (plus
submission/venue-effect spans) replacing the deleted `RUN_SIGNALS`/
`PROCESS_TICKER`/`EXECUTION_DISPATCH` names — recorded through the shared
span primitive (`quant/observability.py`) so backtest and live report
comparable numbers. The removed engine spans MUST NOT leave dangling
telemetry references in `quant/core/`.

#### Scenario: Backtest runs without an emit hook
GIVEN no emit hook is provided
WHEN the `StrategyBase` run path executes in backtest
THEN it produces identical decisions and emits nothing

#### Scenario: Author-body spans recorded with a hook
GIVEN an emit hook is wired
WHEN the run path executes
THEN `FETCH` and `DECIDE` spans are recorded through the shared telemetry primitive

### Requirement: Non-subscription data adapter seam

A strategy MUST be able to consume data that is not bar-subscription shaped —
a sentiment feed, economic calendar, or account snapshot — through its
`fetch` entry: `fetch` yields such frames as plain data and `decide` consumes
them directly. There is no separate adapter/shape node. `decide` MUST be a
pure function of (published frame, now, venue, strategy state) and MUST NOT
read data outside those inputs or wall-clock time; backtest and live run the
same `decide` over the same frames.

#### Scenario: Adapter feeds the author body
GIVEN a strategy whose `fetch` yields a non-subscription feed frame
WHEN `run` dispatches it
THEN it is present in the data `decide` consumes

#### Scenario: Adapter replays identically
GIVEN the same published-frame inputs
WHEN `decide` runs twice in different processes
THEN it produces identical decisions

### Requirement: Session gate authority is pinned

The venue-session gate MUST NOT be strategy-replaceable. The venue's session
calendar (`is_open_at` / forced-close) gates intraday runs via
`StrategyBase.run` and bounds exits regardless of the strategy's cadence: a
strategy MUST NOT schedule around a closed market or consult any clock other
than the venue's calendar.

#### Scenario: Custom schedule cannot bypass a closed market
GIVEN a strategy whose `fetch` is due at a time when the venue is closed
WHEN `run` processes the frame
THEN the author body runs no new entries and exits remain bounded by the venue's forced-close

#### Scenario: Forced close still bounds exits
GIVEN the venue declares a forced close
WHEN a cadence would run the body
THEN exits are still bounded by the venue's forced-close

### Requirement: Typed decision seam

The author-facing seam MUST be fully typed: `decide` returns
`list[Order]` (never `Any`); the injected portfolio is always constructed,
never `None`; the frames `decide` receives are typed data. The
`ExitIntent` type is absent.

#### Scenario: Non-advanced subscription yields an empty frame
GIVEN a strategy whose cadence closed no new frame on this tick
WHEN the author body reads the published data for that cadence
THEN it receives an empty frame, not `None`

#### Scenario: Portfolio is always present
GIVEN any decision tick
WHEN `decide` receives its arguments
THEN `portfolio` is a constructed read-only view, never `None`

### Requirement: Decisions are orders only

The author body MUST return only typed `Order` items (`decide ->
list[Order]`); an exit or reduce is an ordinary `Order` with the opposite
side, author-chosen quantity, and an optional `tag` reason. The
`ExitIntent` type and any exit translation/dispatch (`exit_to_order`,
`_instrument_for`, the `isinstance` dispatch in the deleted
`SubmitDecisionsNode`) MUST be removed; `run` forwards each decision item to
the venue as-is.

#### Scenario: Partial reduce is first-class
GIVEN an open position of 10 shares
WHEN the author body returns a SELL order for 4 shares
THEN the fill reduces the open position to 6 shares (the portfolio's order-book reconciliation applies the reduce; no full-close-only path is consulted)

#### Scenario: Full close is an order too
GIVEN an open position of 10 shares
WHEN the author body returns the opposite-side order at the full open quantity
THEN the fill closes the position and records realized PnL via the normal fill path

#### Scenario: Every decision is submitted as-is
GIVEN the author body returns N typed Orders for a tick
WHEN `run` processes the tick
THEN the venue execution client receives exactly those N orders with no type branching or rewriting

#### Scenario: Seam has no union
GIVEN the decision seam
WHEN the author surface is inspected
THEN `decide` returns `list[Order]` — no `Order | ExitIntent`, no `Any` items

### Requirement: Engine takes no portfolio input and sources it from the venue

`StrategyBase.run` MUST NOT accept a `Portfolio` as host input. On each run
it MUST obtain the account view injected to the author body from the given
venue's account/portfolio access (`venue.reconstruct_portfolio` /
`venue.portfolio`, a Qi `Portfolio` derived from the venue's account state)
and serve data through the venue's data source. A host MUST be able to run a
strategy for a venue that owns both account access and a data source without
injecting either.

#### Scenario: Author body account comes from the venue
- **GIVEN** a `run` driving a strategy through a venue that owns account access
- **WHEN** a run is processed
- **THEN** the author body receives a read-only view of the venue-derived `Portfolio`, and no portfolio was passed to the run

#### Scenario: Data is served from the venue
- **GIVEN** a `run` driving a strategy whose venue owns a data source
- **WHEN** the strategy's fetch/pull reads through the venue
- **THEN** frames come from the venue's data source

#### Scenario: Backtest parity is preserved
- **GIVEN** the backtest venue whose account access is its simulation ledger
- **WHEN** its run path processes a tick
- **THEN** the author body reads the simulation portfolio via the venue, and backtest behavior is unchanged

## REMOVED Requirements

### Requirement: TradingEngine reshaped in place (identity preserved)

**Reason**: The `TradingEngine` class, its import path, `process_strategy`,
and `warmup` are deleted outright; the pipeline is owned by
`StrategyBase.run`, so no reshaped engine identity remains.

**Migration**: Backtester and live trader call `StrategyBase.run(venue,
source)` instead of constructing and calling a `TradingEngine`; the decision
record produced by `run` replaces `engine.transcript`.

### Requirement: Node pipeline with pinned topology

**Reason**: The 8-node pipeline (`ResolveSubscriptions` → `DetermineDue` →
`GateBySession` → `ServeData` → `ShapeEvents` → decide →
`SubmitDecisions` → transcript) is deleted with the engine (nodes.py,
`NODE_ORDER`, typed node frames, `PipelineNodes`).

**Migration**: `StrategyBase.run` is the fixed loop: consume settled frame →
gate by venue session → `fetch` → `decide(data, portfolio)` → submit to the
venue → record. There are no node names, node bodies, or topology
declarations to pin or reject.

### Requirement: Custom scheduling node body

**Reason**: The replaceable `DetermineDue` node body is deleted with the
node pipeline.

**Migration**: Cadence and scheduling now live entirely inside the
strategy's `fetch` (bar alignment via `closed_bar_asof(now, cadence)`
against the strategy's own cursor is one option); uneven or non-calendar
schedules such as session-open plus fixed intraday marks are expressible
there, always venue-session-gated.

