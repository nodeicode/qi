# Observability Specification

## Purpose

Observability primitives, nothing more: named span timing and an optional emit interface. Shadow signals, reconciliation, sidecars, dashboards — everything else is extended functionality developers build on these primitives.

## Requirements

### Requirement: Span timing primitive

The SDK MUST provide a span primitive that records elapsed time for a named stage (the decision body, order submission, a dispatch unit) and MUST keep age (bar staleness) perpendicular to duration (loop/fetch time), so feed skew is never conflated with slowness. Spans MUST cost nothing measurable when unobserved (context-manager overhead only).

#### Scenario: Named stage timing
GIVEN the pipeline dispatches a decision frame
WHEN the stage timings are collected
THEN each stage reports its own duration

#### Scenario: Age and duration are distinct
GIVEN a stale bar and a fast loop
WHEN both metrics are recorded
THEN bar staleness and processing duration are recorded as separate values with separate units

#### Scenario: Unobserved spans are cheap
GIVEN a run with no sink attached
WHEN the pipeline executes spans
THEN decisions and timings are identical to a no-span run with negligible overhead

### Requirement: Optional emit interface

An emit hook MUST accept rows and route them by a closed `kind` set: numeric
measurement rows (span timings, developer-built monitor rows) become metric
series, while structured record rows (the strategy's `decision` frames) are
shipped to the OpenTelemetry log lane the instant they are produced and never
touch metrics. A producer can never invent an off-registry kind that lands in
the wrong lane; an absent hook (no exporter configured) is a no-op at zero
cost.

#### Scenario: No sink, no output
- **GIVEN** a strategy with no emit hook (no exporter configured)
- **WHEN** frames are dispatched
- **THEN** no telemetry is produced and behavior is unchanged

#### Scenario: Sink receives rows
- **GIVEN** an emit hook with both metric and log lanes available
- **WHEN** a measurement row and a `decision` row are emitted
- **THEN** the measurement becomes a metric series and the decision row becomes
  an OpenTelemetry log record

### Requirement: The telemetry lane is bounded on the decision thread

The emit hook MUST be a call into the OpenTelemetry API and nothing more: the
row is recorded or queued on the caller's thread, and every exporter MUST run
on a batch processor that drains on a thread the SDK owns. No exporter and no
queue flush may run on the thread that made the decision. With no exporter
configured the hook MUST be absent (`None`), so a timed span costs its two
clock reads and nothing else. The lane itself MUST live beside the primitives
(`quant.monitor`), because observability is the seam every decision and every
fill crosses and therefore the comparison surface between a research run and a
live one.

#### Scenario: Export is never inline
- **GIVEN** telemetry configured with an exporter
- **WHEN** a decision frame is emitted
- **THEN** every installed processor is a batch processor, so the decision
  thread only enqueues and the exporter runs on an SDK thread

#### Scenario: No exporter, no hook
- **GIVEN** a run with no exporter configured
- **WHEN** the telemetry lane is configured
- **THEN** it returns `None` and an unobserved span reads one monotonic clock
  per side, allocates no span identity and exports nothing

### Requirement: Extension surface for developer-built functionality

The primitives MUST expose enough structure (span lifecycle, row schema, hook registration) for developers to build extended functionality — heartbeat monitors, divergence checks, reconciliation, dashboards — WITHOUT modifying the engine. New extended functionality MUST be implementable as a sink/hook over the emit interface and spans.

#### Scenario: Extended monitor built on primitives
GIVEN a developer wants shadow-signal divergence monitoring
WHEN they implement it against the span + emit primitives
THEN it works without engine changes and consumes the same rows backtest and live produce

### Requirement: Structured record rows stream as OpenTelemetry log records

A strategy's per-frame decision record and each venue-reported fill MUST be
emitted the moment they are made as OpenTelemetry log records: primitives
(`kind`, `strategy`, `ts`) become log attributes for filtering and the full
row is kept verbatim as the compact-JSON body. Both rows carry the closed
record kinds (`decision`, `fill`); measurement rows stay on the metric lane.
Transport MUST be the SDK's batch processor (its own thread) with a bounded
queue so an exporter stall never grows memory; a bridge failure must never
halt the trading path. Fills are rarer than frames, so a per-fill row adds
nothing to frames with no fills.

#### Scenario: The monitor lane sees each record at generation time
- **GIVEN** a strategy wired with the emit hook
- **WHEN** a frame is dispatched (and a fill is reported)
- **THEN** a `decision` log record carrying the record's fields — and, when a
  fill occurred, a `fill` log record with the fill's fields — are in the
  queue at dispatch time

### Requirement: Stdlib-logging bridge is additive and never blocks

An in-repo `logging.Handler` MUST bridge standard log lines to OpenTelemetry
log records, attached idempotently by `configure_telemetry(loggers=...)` to the
loggers a host names. Existing console/file handlers keep running — the bridge
is additive.
The OpenTelemetry API and SDK are base dependencies, so the bridge ships in
base installs; only network export (OTLP) needs the `quant[otel]` extra, and a
host that configures no exporter gets no hook and pays nothing.

#### Scenario: Log lines reach the logs lane
- **GIVEN** monitoring enabled with OpenTelemetry installed
- **WHEN** the host or a strategy logs a line above the bridge level
- **THEN** the line is forwarded to the OpenTelemetry log lane without
  blocking the producer
