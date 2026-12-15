# Spec Delta

## REMOVED Requirements

### Requirement: TradingEngine reshaped in place (identity preserved)

### Requirement: Fixed-size position and manage contracts

### Requirement: Signal cache and warm start

### Requirement: Node pipeline with pinned topology

### Requirement: Custom scheduling node body

### Requirement: Non-subscription data adapter seam

## MODIFIED Requirements

### Requirement: One deterministic decision entry point

All trading decisions MUST flow through `StrategyBase.run(venue)` — there is
no separate orchestrator. `fetch` (the strategy-authored data entry, an async
generator) + `decide` (the author body) + `run` (dispatch) are the whole path.
`run` consumes `fetch` serially and per frame: session gate, venue portfolio
snapshot, author body, typed-`Order` submission to the venue's execution
client, deterministic record. Backtest and live MUST invoke the same `run`
over the same frame stream; the venue is the only divergence.

#### Scenario: Backtest and live drive the same function
- **GIVEN** a backtest run and a live run of the same strategy
- **WHEN** each delivered frame is processed
- **THEN** both invoke the same `StrategyBase.run` path over the same frame
  shape, and any divergence between simulated and live outcomes is
  attributable only to the venue

#### Scenario: Deterministic rerun
- **GIVEN** the same strategy, config, and seeded bar timeline
- **WHEN** `run` executes twice in different processes
- **THEN** the recorded decision records (entries, exits, sizes, orders) are
  identical

### Requirement: Bar-driven scheduling

The strategy's `fetch` MUST walk closed bars served through the venue and
yield one `Delivered` frame per decision; uneven or non-calendar cadences are
loop conditions in `fetch`, not config maps. Producers own timing: no ad-hoc
clocks and no intra-`fetch` data fetches beyond lookback windows. The venue
session calendar bounds the run via `_session_allows` (daily-or-longer
cadences bypass the gate).

#### Scenario: Manage-only bar skips signal work
- **GIVEN** a frame with no newly closed bar for the signal cadence
- **WHEN** `fetch` decides the frame
- **THEN** the author body's manage pass (evaluating portfolio positions) may
  run without signal work or signal fetches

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

### Requirement: Engine takes no portfolio input and sources it from the venue

The pipeline MUST NOT accept a `Portfolio` as host input. On every frame
`StrategyBase._portfolio_view` MUST obtain the account view injected to the
author body from the given venue's account access
(`venue.reconstruct_portfolio(now)` or `venue.portfolio`, falling back to a
fresh `Portfolio` seeded with the config's `INITIAL_CAPITAL`) and serve data
through `venue.data_source`. A host MUST be able to run a strategy for a venue
that owns both account access and a data source without injecting either.

#### Scenario: Author body account comes from the venue
- **GIVEN** a strategy driven through a venue that owns account access
- **WHEN** a `Delivered` frame is dispatched
- **THEN** the author body receives a `read_only()` view of the venue-derived
  `Portfolio`, and no portfolio was passed to the strategy

#### Scenario: Data is served from the venue
- **GIVEN** a strategy whose venue owns a data source
- **WHEN** `fetch` reads a window through the venue
- **THEN** bars come from the venue's data source

#### Scenario: Backtest parity is preserved
- **GIVEN** a backtest venue whose account access is its simulation ledger
- **WHEN** its strategy's `run` dispatches a frame
- **THEN** the author body reads the simulation portfolio via the venue and
  backtest behavior is unchanged

## ADDED Requirements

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

### Requirement: Per-frame dispatch order

For one delivered frame, dispatch MUST be fixed: canonicalize the naive-UTC
instant; venue session gate (`_session_allows`, daily-or-longer cadences run
regardless); venue portfolio snapshot (`_portfolio_view`); author body inside
the `SpanName.DECIDE` span (a raise is contained per frame and later frames
continue); typed-`Order` submission to the venue execution client with
`now`/`cadence` forwarded for the venue-owned fill clock; append the
deterministic record.

#### Scenario: A raised decide fails one frame only
- **GIVEN** a strategy whose `decide` raises on one frame
- **WHEN** its `run` dispatches several frames
- **THEN** the failing frame is logged and skipped, and later frames still
  produce records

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
