# Spec Delta

## MODIFIED Requirements

### Requirement: Optional emit interface

An emit hook MUST accept rows and route them by a closed `kind` set: numeric
measurement rows (span timings, developer-built monitor rows) become metric
series, while structured record rows (the strategy's `decision` frames) are
shipped to the OpenTelemetry log lane the instant they are produced and never
touch metrics. A producer can never invent an off-registry kind that lands in
the wrong lane; an absent hook or absent extra is a no-op at zero cost.

#### Scenario: No sink, no output
- **GIVEN** a strategy with no emit hook (or no OpenTelemetry extra)
- **WHEN** frames are dispatched
- **THEN** no telemetry is produced and behavior is unchanged

#### Scenario: Sink receives rows
- **GIVEN** an emit hook with both metric and log lanes available
- **WHEN** a measurement row and a `decision` row are emitted
- **THEN** the measurement becomes a metric series and the decision row becomes
  an OpenTelemetry log record

## ADDED Requirements

### Requirement: Structured record rows stream as OpenTelemetry log records

A strategy's per-frame decision record MUST be emitted the moment it is made
as an OpenTelemetry log record: primitives (`kind`, `strategy`, `ts`) become
log attributes for filtering and the full row is kept verbatim as the
compact-JSON body. Transport MUST be the SDK's batch processor (its own
thread); a bridge failure must never halt the trading path.

#### Scenario: The monitor lane sees each record at generation time
- **GIVEN** a strategy wired with the emit hook
- **WHEN** a frame is dispatched
- **THEN** a `decision` log record carrying the record's fields is in the
  queue at dispatch time

### Requirement: Stdlib-logging bridge is additive and never blocks

An in-repo `logging.Handler` MUST bridge standard log lines to OpenTelemetry
log records, attached idempotently to the trader and strategy loggers at
boot. Existing console/file handlers keep running — the bridge is additive.
Without the `quant[otel]` extra the bridge MUST NOT be installed and `emit`
is a no-op at zero cost.

#### Scenario: Log lines reach the logs lane
- **GIVEN** monitoring enabled with OpenTelemetry installed
- **WHEN** the trader or a strategy logs a line above the bridge level
- **THEN** the line is forwarded to the OpenTelemetry log lane without
  blocking the producer
