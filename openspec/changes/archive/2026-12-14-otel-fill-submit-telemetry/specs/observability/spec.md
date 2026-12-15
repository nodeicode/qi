# Spec Delta

## MODIFIED Requirements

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
