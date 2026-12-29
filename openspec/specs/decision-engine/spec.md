# Decision Engine Specification

## Purpose

The shared, deterministic decision pipeline: backtest and live execute the
same `StrategyBase.run` over the same decisions, so research-to-live parity is
structural, not duplicated. The pipeline is the one place Qi is opinionated;
everything else is replaceable behind the venue seam and the handler the host
injects onto the strategy.

## Requirements

### Requirement: Decision transcript

Each dispatched frame MUST append a deterministic record `{now, decisions,
fills}` to `strategy.records` with no wall-clock timestamps, so replay of
(fetch order + author body + venue) reproduces identical decisions. `now` is
the naive-UTC delivery instant; `decisions`/`fills` are stable primitive
records of typed orders and venue-reported fills.

#### Scenario: Transcript replays identically
- **GIVEN** the recorded records of a run
- **WHEN** replayed with the same body and venue
- **THEN** decisions reproduce byte-identically

#### Scenario: Golden suite re-pinned on the transcript
- **GIVEN** the reshaped `StrategyBase`
- **WHEN** `quant/tests/backtest/config.py`, `_replay_runner.py`,
  `test_determinism_two_process.py`, and `test_golden_regression.py` run
- **THEN** they replay `strategy.records` of the transformed path and pass (no
  legacy engine branch is pinned)

### Requirement: End-to-end parity proof (declarative capstone)

The change MUST ship an end-to-end parity test that drives the **same
declarative reference strategy** (`example_equity`) through the backtest venue
AND a live venue (offline, same deterministic synthetic fixture) via the one
`StrategyBase.run(venue)`, asserting: each venue's path is deterministic
across reruns; both venues run the same `fetch` + `decide` + `run` and trade;
and the recorded decisions are identical **until the first venue-reconciled
divergence** (a fill priced by the venue feed). Because the author body sizes
and evaluates risk against the injected read-only Portfolio, once fills price
differently the Portfolio — and thus later decisions — legitimately diverge;
the divergence is therefore attributable to the venue's fills, never to a
difference in the decision pipeline. This MUST upgrade
`quant/tests/backtest/test_all_primitives_parity.py` onto `StrategyBase.run`
through the two venues, and freeze the reference strategy's output to a golden
artifact a fresh run reproduces exactly.

#### Scenario: Same declarative strategy through both venues
- **GIVEN** one declarative `example_equity` and the same synthetic fixture
- **WHEN** its `run` executes through the backtest venue and through a live
  venue
- **THEN** both drive the same `StrategyBase.run` over the same frame stream,
  both record decision records and trade, and the decisions match for every
  frame before the first venue-reconciled fill diverges

#### Scenario: Each venue path is deterministic
- **GIVEN** the live path (and the backtest path)
- **WHEN** it runs twice over the same fixture
- **THEN** the records are identical for both runs

#### Scenario: Golden artifact reproduces exactly
- **GIVEN** the frozen golden artifact of the reference strategy
- **WHEN** a fresh run executes
- **THEN** the run reproduces the artifact exactly

#### Scenario: Parity failure points at a seam, not a decision
- **GIVEN** a divergence between backtest and live outcomes
- **WHEN** it is diagnosed
- **THEN** the divergence is attributable to the venue client (fills), never
  to a difference in `StrategyBase.run`

### Requirement: One deterministic decision entry point

All trading decisions MUST flow through `StrategyBase.run(venue)` — there is
no separate orchestrator. `fetch` (the strategy-authored data entry, an async
generator) + `decide` (the author body) + `run` (dispatch) are the whole path.
`run` consumes `fetch` serially and per frame: session gate, venue portfolio
snapshot, author body, typed-`Order` submission to the venue's execution
client, deterministic record. Backtest and live MUST invoke the same `run`
over the same frame stream; the environment (the injected handler and the
venue's execution client) is the only divergence.

#### Scenario: Backtest and live drive the same function
- **GIVEN** a backtest run and a live run of the same strategy
- **WHEN** each delivered frame is processed
- **THEN** both invoke the same `StrategyBase.run` path over the same frame
  shape, and any divergence between simulated and live outcomes is
  attributable only to the environment (the injected handler's series and the
  venue's fills)

#### Scenario: Deterministic rerun
- **GIVEN** the same strategy, config, and seeded bar timeline
- **WHEN** `run` executes twice in different processes
- **THEN** the recorded decision records (entries, exits, sizes, orders) are
  identical

### Requirement: Event-driven delivery

A strategy's `fetch` MUST await the `feed` of the handler it was given and
yield one `Delivered` frame per item the handler delivers. The handler owns
waiting: it hands over a frame when a bar settles (live) or when it replays
one from the series it holds (backtest). Nothing on the consumer path may
poll, sleep, or read a clock to discover that a bar closed; a `fetch` that
wants an uneven or non-calendar cadence expresses that as a loop condition
over the delivered items, not as a config map or a timer. The venue session
calendar bounds the run via `_session_allows` (daily-or-longer cadences
bypass the gate).

#### Scenario: Frames arrive by delivery, not by polling
- **GIVEN** a strategy whose `fetch` awaits its handler's feed
- **WHEN** the handler settles a bar
- **THEN** the awaited item resolves and `fetch` yields one `Delivered` frame,
  with no clock read or sleep in the `fetch` body

#### Scenario: An empty frame still dispatches
- **GIVEN** a delivered item whose frame is empty (the event precedes every bar
  the handler holds)
- **WHEN** `fetch` yields it
- **THEN** the author body runs on the empty payload rather than the frame
  being skipped or the run stalling

#### Scenario: Closed session gates the run
- **GIVEN** a frame outside the venue's session calendar
- **WHEN** the pipeline would dispatch an intraday frame
- **THEN** the frame is skipped; entries do not run and exits are bounded by
  the venue's forced-close

#### Scenario: Signal bar runs full pipeline
- **GIVEN** a frame whose closed bars are due
- **WHEN** `fetch` yields it
- **THEN** the author body runs over the delivered closed bars, and its
  decisions are recorded and submitted

### Requirement: Adjusted-bar invariant

Decision frames MUST be built from adjusted bars only in both environments:
a handler answers the adjusted kind for decisions and a separate raw kind for
execution pricing. Raw-close pricing MUST be confined to backtest-only
execution (tradable-space exits) and MUST NOT be readable by the author body
on the live path.

#### Scenario: Raw close not available to decisions
GIVEN the live path
WHEN the author body reads a decision frame
THEN no raw-close column is present or readable

#### Scenario: Backtest prices exits in tradable space
GIVEN a backtest run with `Raw_Close` attached to frames
WHEN fills are simulated
THEN execution is priced on the raw close while the author body runs on adjusted bars

### Requirement: Entry gating and sizing

The pipeline MUST NOT own entry gating or sizing. There is no
`should_enter`/`check_entry_gate`, no `SIZING_STRATEGIES`/`SizingRegistry`,
and no engine-side gate on the path. The author body `decide` decides entries
and sizes from instrument contract facts plus the injected read-only
`Portfolio`, returning a target expressed as a typed `Order`.

#### Scenario: Entry outside gate window blocked
- **GIVEN** an entry the author body evaluates outside its own gate
- **WHEN** the frame is dispatched
- **THEN** no order is produced for that instrument (the body's own gate runs —
  no engine-side gate is consulted)

#### Scenario: Author owns the gate
- **GIVEN** the author body runs on a delivered frame
- **WHEN** it evaluates an entry
- **THEN** the gate decision is the body's own expression over typed data and
  account state

#### Scenario: No sizing registry on the path
- **GIVEN** an entry decision
- **WHEN** a quantity is produced
- **THEN** it comes from the author body's sizing over instrument facts + the
  Portfolio, and `size_for_signal`/`SIZING_STRATEGIES` are absent from
  `quant/core/`

#### Scenario: Canonical position request
- **GIVEN** an order produced by the author body
- **WHEN** it is submitted
- **THEN** it follows the canonical typed-`Order` schema (`quant/order.py`)
  shared with execution and portfolio

### Requirement: Parity telemetry neutrality

The pipeline MUST accept an optional emit hook and MUST behave identically
without one. All pipeline timing MUST use the shared span primitive and each
decision record MUST be streamed the instant it is made, so backtest and live
report comparable numbers.

#### Scenario: Backtest runs without monitor
- **GIVEN** no emit hook is provided
- **WHEN** the pipeline runs in backtest
- **THEN** it produces identical decisions and emits nothing

#### Scenario: Spans recorded with hook
- **GIVEN** an emit hook is wired
- **WHEN** the pipeline runs
- **THEN** the `DECIDE` span and per-record events are recorded through the
  shared telemetry primitives

### Requirement: Author-body observability

The pipeline MUST keep the telemetry neutrality contract: it runs identically
with or without an emit hook. The author body MUST run inside a `DECIDE`
span, and each deterministic record MUST be streamed to the emit hook the
instant it is made (a wall-clock `ts` appears only on the emitted event, never
on the record), all through the shared span/emit primitives
(`quant/observability.py`) so backtest and live report comparable numbers.

#### Scenario: Backtest runs without an emit hook
- **GIVEN** no emit hook is provided
- **WHEN** the pipeline runs in backtest
- **THEN** it produces identical decisions and emits nothing

#### Scenario: Author-body spans recorded with a hook
- **GIVEN** an emit hook is wired
- **WHEN** the pipeline runs
- **THEN** `DECIDE` spans and per-record events are recorded through the
  shared telemetry primitives

### Requirement: Session gate authority is pinned

The venue-session gate MUST NOT be strategy-replaceable. The venue's session
calendar (`is_open_at` / forced-close) gates intraday delivered frames and
bounds exits regardless of any cadence the strategy's `fetch` chooses: a
strategy MUST NOT schedule around a closed market.

#### Scenario: Custom schedule cannot bypass a closed market
- **GIVEN** a strategy whose `fetch` yields a frame when the venue is closed
- **WHEN** the pipeline dispatches the intraday frame
- **THEN** the frame is skipped and exits remain bounded by the venue's
  forced-close

#### Scenario: Forced close still bounds exits
- **GIVEN** the venue declares a forced close
- **WHEN** any fetched frame would run the body
- **THEN** exits are still bounded by the venue's forced-close

### Requirement: Typed decision seam

The author-facing seam MUST be fully typed: `decide(data, portfolio)` takes a
delivered frame and a `read_only()` portfolio and returns `list[Order]`
(never `Any`). The delivered `data` is the exact payload `fetch` yielded —
never `None`; the injected portfolio is always constructed, never `None`. The
deleted node Input/Output contract does not exist on this surface.

#### Scenario: An empty delivered frame is not `None`
- **GIVEN** a strategy whose `fetch` yields a frame with no new closed bar
- **WHEN** the author body reads it
- **THEN** it receives the delivered payload (an empty window when no bar
  closed), not `None`

#### Scenario: Portfolio is always present
- **GIVEN** any dispatched frame
- **WHEN** `decide` receives its arguments
- **THEN** `portfolio` is a constructed `read_only()` view of the
  venue-sourced snapshot, never `None`

### Requirement: Decisions are orders only

The author body MUST return only typed `Order` items (`decide -> list[Order]`);
an exit or reduce is an ordinary `Order` with the opposite side, author-chosen
quantity, and an optional `tag` reason. The `ExitIntent` type and the engine's
exit translation (`exit_to_order`, `_instrument_for`, the `isinstance`
dispatch in `SubmitDecisionsNode`) are gone; the pipeline forwards each
decision item to the venue's execution client as-is.

#### Scenario: Partial reduce is first-class
- **GIVEN** an open position of 10 shares
- **WHEN** the author body returns a SELL order for 4 shares
- **THEN** the fill reduces the open position to 6 shares (the portfolio's
  order-book reconciliation applies the reduce; no full-close-only path is
  consulted)

#### Scenario: Full close is an order too
- **GIVEN** an open position of 10 shares
- **WHEN** the author body returns the opposite-side order at the full open
  quantity
- **THEN** the fill closes the position and records realized PnL via the
  normal fill path

#### Scenario: Every decision is submitted as-is
- **GIVEN** the author body returns N typed Orders for a frame
- **WHEN** the frame is dispatched
- **THEN** the pipeline sends exactly those N orders to the venue execution
  client with no type branching or rewriting

#### Scenario: Seam has no union
- **GIVEN** the decision seam
- **WHEN** the author surface is inspected
- **THEN** `decide` returns `list[Order]` — no `Order | ExitIntent`, no `Any`
  items

### Requirement: Engine takes no portfolio input and sources it from the venue

The pipeline MUST NOT accept a `Portfolio` as host input. On every frame
`StrategyBase._portfolio_view` MUST obtain the account view injected to the
author body from the given venue's account access
(`venue.reconstruct_portfolio(now)` or `venue.portfolio`, falling back to a
fresh `Portfolio` seeded with the config's `INITIAL_CAPITAL`). The pipeline
MUST NOT hold, fetch, or serve data: the strategy reads the handler the host
injected onto it. A host MUST be able to run a strategy for a venue that owns
account access without also handing the pipeline an account.

#### Scenario: Author body account comes from the venue
- **GIVEN** a strategy driven through a venue that owns account access
- **WHEN** a `Delivered` frame is dispatched
- **THEN** the author body receives a `read_only()` view of the venue-derived
  `Portfolio`, and no portfolio was passed to the strategy

#### Scenario: Data is served by the injected handler, not the pipeline
- **GIVEN** a strategy whose host injected a handler and a venue
- **WHEN** `fetch` awaits that handler's feed
- **THEN** bars come from the handler the strategy holds, and the pipeline
  itself holds and reads no data

#### Scenario: Backtest parity is preserved
- **GIVEN** a backtest venue whose account access is its simulation ledger
- **WHEN** its strategy's `run` dispatches a frame
- **THEN** the author body reads the simulation portfolio via the venue and
  backtest behavior is unchanged

### Requirement: StrategyBase is the one pipeline

A strategy MUST be one class on `StrategyBase`: it carries the declarative
surface (`name`, `config`, `instruments`, `venue`), implements `fetch` (an
async generator — the data entry) and `decide` (the single author body
returning typed `Order`s only), and inherits `run(venue)`. Construction MUST
reject a strategy missing `fetch` or `decide`, carrying a non-
`BaseStrategyConfig` config, or declaring an unregistered venue id — each
error names what is missing. `Delivered(data, now, cadence)` is the minimal
frame payload (no feed identity).

#### Scenario: Missing fetch is rejected at construction
- **GIVEN** a strategy class that overrides `decide` but not `fetch`
- **WHEN** it is constructed
- **THEN** construction raises a readable error naming the missing `fetch`

#### Scenario: Valid strategy constructed
- **GIVEN** a strategy implementing `fetch` and `decide` with a
  `BaseStrategyConfig` and a registered venue id
- **WHEN** it is constructed
- **THEN** construction succeeds and `run(venue)` drives the pipeline

### Requirement: The run owns cancellation

`run(venue, stop=...)` MUST own cancellation: with a stop event, every awaited
next frame MUST be raced against that event, so a feed blocked on a bar that
never settles ends as soon as the caller stops. The stop MUST win by
cancelling the pending frame wait and then closing the generator, so the
author's `finally` cleanup and the handler's own teardown run before the run
returns, no task is left pending, and the run returns the records collected so
far. Without a stop event the frames MUST be awaited plainly, and an exhausted
source MUST end the run normally.

#### Scenario: A blocked feed ends on stop
- **GIVEN** a strategy feed blocked awaiting a bar that never settles
- **WHEN** its stop event is set
- **THEN** the pending frame wait is cancelled, the generator is closed, its
  `finally` runs, and the run returns the records collected so far

#### Scenario: A finished run leaves nothing pending
- **GIVEN** a run that completed or was stopped
- **WHEN** the event loop inspects its tasks
- **THEN** no task or callback from the run is left pending

#### Scenario: No stop event means plain awaits
- **GIVEN** a run started without a stop event
- **WHEN** its source is exhausted
- **THEN** the run ends normally and returns every record it produced

### Requirement: Per-frame dispatch order

For one delivered frame, dispatch MUST be fixed: canonicalize the naive-UTC
instant; venue session gate (`_session_allows`, daily-or-longer cadences and
cadence-less frames run regardless); venue portfolio snapshot
(`_portfolio_view`); author body inside the `SpanName.DECIDE` span; typed-`Order`
submission to the venue execution client with `now`/`cadence` forwarded for the
venue-owned fill clock, measured by the `SpanName.DECISION_SUBMIT` span; append
the deterministic record.

Both containment points MUST hold: a raising `decide` fails only that frame, and
a raising submission fails only that order — the frame is still recorded, sibling
fills survive, and later frames dispatch (a live execution client raises on
ordinary broker conditions, so the fence is load-bearing). A frame with no
cadence MUST be allowed. The fetch generator MUST be closed when the run ends so
author cleanup runs at run end.

#### Scenario: A raised decide fails one frame only
- **GIVEN** a strategy whose `decide` raises on one frame
- **WHEN** its `run` dispatches several frames
- **THEN** the failing frame is logged and skipped, and later frames still
  produce records

#### Scenario: A raised submission fails one order only
- **GIVEN** an execution client that raises for one order in a multi-order frame
- **WHEN** the frame is dispatched
- **THEN** the frame is recorded, the raising order records `None`, sibling
  orders keep their fills, and later frames still dispatch

### Requirement: Decision records are streamed the instant they are made

The per-frame record MUST be emitted to the monitor the moment it is appended
— the event carries the record plus a wall-clock `ts` and the strategy tag,
under a structured record kind (`decision`) the metrics lane routes to the
OpenTelemetry logs lane. An absent emit hook is a no-op at zero cost.

#### Scenario: Monitor sees each record as it happens
- **GIVEN** a strategy wired with a monitor emit hook
- **WHEN** a frame is dispatched
- **THEN** the hook receives one `decision`-kind event containing the record,
  the strategy tag, and a wall-clock `ts`, at dispatch time
