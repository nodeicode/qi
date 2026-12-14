# Spec Delta

## MODIFIED Requirements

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

## ADDED Requirements

### Requirement: One worker thread per strategy runs strategy.run

The trader MUST supervise one `asyncio.run(strategy.run(venue, stop=...))` per
strategy in its own daemon worker thread — the strategy's own `fetch` loop
drives its cadence; there is no shared engine tick. The supervisor loop only
polls the config backend and sleeps; a worker that dies MUST log loudly and is
not silently restarted (the monitor plane sees the divergence).

#### Scenario: Strategies drive themselves
- **GIVEN** a trader with two strategies
- **WHEN** it starts
- **THEN** one worker thread per strategy runs its `strategy.run(venue,
  stop=...)`, and stopping the trader sets each worker's stop event and joins
  it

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
