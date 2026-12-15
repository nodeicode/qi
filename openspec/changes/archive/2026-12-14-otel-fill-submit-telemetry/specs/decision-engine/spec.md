# Spec Delta

## MODIFIED Requirements

### Requirement: Per-frame dispatch order

For one delivered frame, dispatch MUST be fixed: canonicalize the naive-UTC
instant; venue session gate (`_session_allows`, daily-or-longer cadences run
regardless); venue portfolio snapshot (`_portfolio_view`); author body inside
the `SpanName.DECIDE` span (a raise is contained per frame and later frames
continue); typed-`Order` submission to the venue execution client with
`now`/`cadence` forwarded for the venue-owned fill clock — measured by the
`SpanName.DECISION_SUBMIT` span, producing a `decision_submit_ns` latency
histogram per submission (a missing emit hook is a no-op); append the
deterministic record.

#### Scenario: A raised decide fails one frame only
- **GIVEN** a strategy whose `decide` raises on one frame
- **WHEN** its `run` dispatches several frames
- **THEN** the failing frame is logged and skipped, and later frames still
  produce records
