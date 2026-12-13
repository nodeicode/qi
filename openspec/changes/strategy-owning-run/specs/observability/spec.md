# Spec Delta

## ADDED Requirements

### Requirement: Decision-path and delivery observability

The strategy run path MUST emit named spans/observations through the shared
emit interface when a hook is present and MUST behave identically and emit
nothing without one. The run path MUST record a `FETCH` span around the
strategy's fetch entry and a `DECIDE` span around the author body
(`decide`), plus submission/venue-effect spans; live delivery MUST record an
`emit_to_process_ms` observation measured from a pushed frame's monotonic
emit stamp to the instant the consumer wakes, and the monitor heartbeat MUST
become a strategy-set series (per-strategy cadence lag/drift + per-feed
store-bounds). Span producers live in `StrategyBase.run` and the venue; no
engine-owned span producers remain.

#### Scenario: Run without a hook emits nothing
GIVEN no emit hook is provided
WHEN the run path executes
THEN decisions are identical to a no-span run and nothing is emitted

#### Scenario: FETCH and DECIDE spans recorded with a hook
GIVEN an emit hook is wired
WHEN the run path executes
THEN a `FETCH` span around the fetch entry and a `DECIDE` span around `decide` are recorded through the shared telemetry primitive

#### Scenario: Emit-to-process latency is observed live
GIVEN a settled frame pushed with a monotonic `_emit` stamp
WHEN the consumer's queue read wakes
THEN an `emit_to_process_ms` observation (min/p50/p95/max) is emitted

#### Scenario: Monitor heartbeat is strategy-set
GIVEN a running trader with several strategies
WHEN the monitor heartbeat is emitted
THEN it carries per-strategy cadence lag/drift and per-feed store-bounds series rather than a single shared wall-clock pace
