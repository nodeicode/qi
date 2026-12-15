# Spec Delta

## MODIFIED Requirements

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
