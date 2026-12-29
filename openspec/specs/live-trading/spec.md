# live-trading Specification

## Purpose

Defines the live trader as a thin venue orchestrator: it resolves each declared strategy to a venue (which itself owns broker auth, the account, ordering, and its session), injects the concrete data handler that strategy reads, and runs the shared decision engine through that venue, so a strategy's live execution is a truthful preview of its backtest across any number of venues and handlers.

## Requirements

### Requirement: Live trader resolves each strategy to a venue

The live trader MUST resolve every declared strategy to a venue by the venue id the strategy declares (`config.venue`), building one venue instance per distinct id and sharing it across all strategies that trade that id. Strategies declaring different venues MUST run concurrently in one trader without a boot-time conflict error.

#### Scenario: Strategies on the same venue share one venue instance
- **GIVEN** two strategies that both declare venue "alpaca"
- **WHEN** the trader is constructed
- **THEN** both strategies are dispatched through the same "alpaca" venue object

#### Scenario: Strategies on different venues run concurrently
- **GIVEN** a strategy declaring venue "alpaca" and another declaring a distinct registered venue id
- **WHEN** the trader is constructed and runs a tick
- **THEN** each strategy is dispatched through its own venue and neither is rejected for a conflicting declaration

### Requirement: The trader injects each strategy's handler and addresses broker concerns through the venue

The live trader MUST build one broker-backed data handler per venue id and inject it onto every strategy that venue serves, so each strategy owns the handler it reads in `fetch`. The trader MUST obtain broker clients, order placement, the account, and the session for a strategy exclusively through that strategy's venue, and it MUST NOT hold a broker object, a shared portfolio, or a duplicate session tracker. A venue MUST NOT serve data: data sourcing lives in the handler the trader builds and injects.

#### Scenario: Every strategy is handed its handler
- **GIVEN** a trader booting a book of strategies
- **WHEN** the runs start
- **THEN** each strategy's `data` attribute is the broker-backed handler for its venue id, and its `fetch` reads that handler

#### Scenario: A config update binds the new handler
- **GIVEN** a running trader whose config adds a strategy
- **WHEN** the update is applied
- **THEN** the new instance is bound to its venue's handler before its run starts, so no strategy runs without a source

#### Scenario: Account and session live behind the venue
- **GIVEN** a strategy bound to a venue
- **WHEN** the pipeline reads its account or evaluates its session
- **THEN** both reads go through the venue, never through trader-held singletons

### Requirement: Live trader gates the tick on the venue session

The session gate MUST live in the pipeline, per frame: `StrategyBase._session_allows`
gates each delivered frame on the venue's session calendar (`venue.is_open_at`),
bypassed for daily-or-longer cadences that represent a whole trading session.
There is no separate `MarketSchedule`; a frame with no cadence is allowed — its
producer decided the timing.

#### Scenario: Closed venue skips dispatch
- **GIVEN** a venue whose session is closed
- **WHEN** an intraday frame is delivered
- **THEN** the frame is skipped and produces no decision record

#### Scenario: Per-strategy venue session drives entry
- **GIVEN** a strategy whose venue answers `is_open_at`
- **WHEN** a frame is delivered inside the session
- **THEN** the frame dispatches and entries may run; the gate is the venue's
  calendar, applied per frame, not a separate trader-side schedule

### Requirement: Live trader recovers state from the venue's account access

The live trader MUST reconstruct each venue's open and settled positions and account state from that venue's account/portfolio access at boot (for a live venue, the real broker account; for backtest, the simulation ledger). The venue account access is the sole source of truth: the trader MUST NOT maintain a parallel per-strategy live-position mirror AND MUST NOT read or write a persisted local portfolio snapshot on the live decision path.

#### Scenario: Restart reconstructs positions from the account
- **GIVEN** a live venue connected to a broker account with open positions
- **WHEN** a new trader starts and accesses the venue's account
- **THEN** the venue's `Portfolio` is reconstructed from the broker account

#### Scenario: No parallel mirror or local snapshot is maintained
- **GIVEN** a running trader with open positions
- **WHEN** the trader's per-tick state is inspected and the restart path is exercised
- **THEN** the only live-position source is the venue's account access, and no `trader_state.json` / portfolio snapshot is read or written by the live trader

### Requirement: Live account/portfolio is venue-scoped

Each venue MUST derive its own account view by default, so a strategy reads its venue's account state; a cross-venue shared ledger MUST be an explicit opt-in that points several venues at one `Portfolio`. Fills a venue's execution client reconciles with the broker appear on that venue's next account reconstruction.

#### Scenario: One account view per venue by default
- **GIVEN** two venues each with active strategies and no shared-ledger override
- **WHEN** each strategy reads its account
- **THEN** each reads its own venue's derived portfolio

#### Scenario: A shared ledger across venues is an explicit opt-in
- **GIVEN** a trader configured to point multiple venues at one shared portfolio
- **WHEN** account state is read
- **THEN** all those venues expose the single combined portfolio

### Requirement: Live trader module imports are deliberate

The live trader module MUST place framework imports at module level; a function-level import is permitted only when it exists to defer a heavy or optional dependency (for example the SSM backend's boto3 or the OpenTelemetry monitor extra), and such an import MUST carry a comment stating the dependency it defers. The project's linter MUST flag any accidental function-level import.

#### Scenario: Accidental function-level imports are flagged
- **GIVEN** a change that introduces a framework import inside a function without an opt-out comment
- **WHEN** the linter runs
- **THEN** the import is reported

#### Scenario: Deliberate lazy imports stay inline and annotated
- **GIVEN** an import that exists to defer an optional dependency
- **WHEN** the module is inspected
- **THEN** the import is inline and carries a comment naming the deferred dependency

### Requirement: One shared loop runs one task per strategy

The trader MUST run every strategy's `run(venue, stop=...)` as one task on a
single process-wide asyncio loop served by one daemon thread, awaited exactly
once. A live run awaits the frame its handler delivers, so a waiting run MUST
cost no thread and MUST NOT be polled, ticked, or restarted: there is no shared
heartbeat and no engine clock on the strategy path. A run that ends on its own
— its source stopped delivering, or the strategy raised — MUST be logged
loudly and left finished, never silently restarted, so the monitor plane sees a
stopped strategy rather than a revived one. Stopping MUST set each run's stop
event and wait (bounded) for its task to end before the loop goes away.

The supervisor's own loop is the config plane: its only periodic act is
polling the runtime-config backend, and an adopted change is applied on the
strategy loop so the book can never mutate in the middle of a decision.

A venue id that cannot be constructed as a live venue MUST fail at boot with an
actionable message naming the fix, never a bare constructor error.

#### Scenario: Strategies drive themselves on one loop
- **GIVEN** a trader with two strategies
- **WHEN** it starts
- **THEN** each strategy's `run(venue, stop=...)` is one task on the shared
  loop, awaited once, and stopping the trader sets each run's stop event and
  waits for its task to end

#### Scenario: A waiting run holds no thread
- **GIVEN** a live run awaiting its handler's next frame
- **WHEN** the process's threads are inspected
- **THEN** the run occupies no thread of its own — the loop's single thread
  serves the whole book

#### Scenario: A run that ends by itself is reported, not restarted
- **GIVEN** a strategy run whose source stopped delivering for good
- **WHEN** the run's task completes
- **THEN** the trader logs it loudly and starts no replacement run

#### Scenario: A non-live venue id fails with an actionable message
- **GIVEN** a strategy config declaring a venue id that is not a live venue
- **WHEN** the trader builds its venues
- **THEN** boot fails with a message naming the constraint and the fix, not a
  bare constructor `TypeError`

### Requirement: No supervisor heartbeat or supervisor telemetry

The supervisor MUST emit no heartbeat and no telemetry of its own; each
strategy run's rows (spans + decision records) carry the monitor plane's view.
The supervisor loop is a config poll and an idle wait, nothing more.

#### Scenario: The supervisor loop stays quiet
- **GIVEN** a running supervisor with monitoring enabled
- **WHEN** a loop cycle elapses
- **THEN** no monitor event is emitted by the supervisor itself

### Requirement: Strategy records and stdlib log lines ship to OpenTelemetry in real time

Each strategy's per-frame decision record MUST be emitted the instant it is
made, and stdlib log lines from the trader/strategy loggers MUST be bridged to
OpenTelemetry log records via an in-repo logging handler attached at boot —
both non-blocking (the SDK's batch processor drains on its own thread) and
both no-ops without the `quant[otel]` extra. The metrics lane carries
timings; the logs lane carries records.

#### Scenario: A decision appears in logs immediately
- **GIVEN** a live strategy with monitoring enabled
- **WHEN** a frame is dispatched
- **THEN** the decision record reaches the OpenTelemetry log lane at dispatch
  time, and the trader's standard log lines reach the same lane
