# live-trading Specification

## Purpose

Defines the live trader as a thin venue orchestrator: it resolves each declared
strategy to a venue (which itself owns broker auth, the account, ordering, and
its session), builds one broker-backed handler per data role, constructs each
strategy with those handlers through the builder its registry entry declares,
and runs the shared decision pipeline through that venue — so a strategy's live
execution is a truthful preview of its backtest across any number of venues and
handlers.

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

### Requirement: Live trader builds one handler per data role and composes with it

The live trader MUST build one broker-backed data handler per data role
("bars", "quotes", …), owned by the trader and reused across config updates (so
composing a strategy never reopens credentials or discards a warm stream), and
MUST hand that named map to its loader. The loader MUST construct each strategy
through the builder its registry entry declares, passing an environment that
carries the map, so the strategy holds its handlers from construction on; it
MUST NOT attach anything to a constructed instance. A strategy registered
without a builder MUST be constructed with no arguments; a strategy that reads
but was built without a handler raises its own clear error from `fetch`. The
trader MUST NOT hand a data handler to the venue — a venue serves no data — and
MUST NOT hold a broker object, a separate portfolio, or a duplicate session
tracker: broker auth and account state stay on the venue, and the handlers stay
on the strategies.

#### Scenario: Strategies hold the roles they read
- **GIVEN** two strategies that read the "bars" role and one that reads "quotes"
- **WHEN** the trader composes them
- **THEN** each holds the handler the trader built for the role its builder
  asked for, and every venue holds no data handler at all

#### Scenario: A config update composes the newly added strategy
- **GIVEN** a running trader and a config update that adds a strategy
- **WHEN** the trader reconciles the update
- **THEN** the added instance is constructed with the named handlers before its
  worker starts, and the existing handlers are reused rather than rebuilt

#### Scenario: Strategies reading different series stay independent
- **GIVEN** two strategies that read different series from their own handlers
- **WHEN** both run
- **THEN** each read resolves on the handler the trader constructed that
  strategy with, with no shared protocol between the two

### Requirement: Shutdown stops the handlers it started

On shutdown the trader MUST stop the live ingestion of every handler it built,
asking each one to stop rather than reaching into its stream internals, and MUST
be safe when a handler started no stream. A failed stop MUST be logged and MUST
NOT abort the rest of the shutdown.

#### Scenario: Shutdown stops each handler once
- **GIVEN** a running trader with handlers for two venue ids
- **WHEN** it shuts down
- **THEN** each handler's live ingestion is stopped and reads fall back to
  cache/REST

#### Scenario: A handler with no stream stops harmlessly
- **GIVEN** a handler that never started a live stream
- **WHEN** shutdown stops it
- **THEN** the call is a no-op and shutdown continues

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

### Requirement: One worker thread per strategy runs strategy.run

The trader MUST supervise one `asyncio.run(strategy.run(venue, stop=...))` per
strategy in its own daemon worker thread — the strategy's own `fetch` loop
drives its cadence; there is no shared engine tick. Because a live `fetch`
delivers the bars it can serve and returns when caught up (it MUST NOT replay
the served history or block waiting for the next bar), the worker MUST
re-invoke `run` until the stop event is set, with a bounded wait between passes
so a caught-up tail cannot spin. A live `fetch` MUST start at the newest closed
bar on a fresh boot and at a strategy-held watermark afterwards, so each pass
picks up only newly closed bars and never decides the same bar twice. The
supervisor loop only polls the config backend and sleeps; a worker that dies
MUST log loudly and is not silently restarted.

A venue id that cannot be constructed as a live venue MUST fail at boot with an
actionable message naming the fix, never a bare constructor error.

#### Scenario: Strategies drive themselves
- **GIVEN** a trader with two strategies
- **WHEN** it starts
- **THEN** one worker thread per strategy runs `strategy.run(venue,
  stop=...)`, re-invoking it until stopped, and stopping the trader sets each
  worker's stop event and joins it

#### Scenario: A live pass delivers only newly closed bars
- **GIVEN** a strategy whose bound handler holds a long bar history
- **WHEN** the strategy's `fetch` runs for the first time and again after a new
  bar closes
- **THEN** the first pass starts at the newest closed bar (not the history) and
  the second pass delivers only bars past the watermark

#### Scenario: A non-live venue id fails with an actionable message
- **GIVEN** a strategy config declaring a venue id that is not a live venue
- **WHEN** the trader builds its venues
- **THEN** boot fails with a message naming the constraint and the fix, not a
  bare constructor `TypeError`

### Requirement: No supervisor heartbeat or supervisor telemetry

The supervisor MUST emit no heartbeat and no telemetry of its own; each
strategy's worker rows (spans + decision records) carry the monitor plane's
view. The supervisor loop is a config poll and a sleep, nothing more.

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
