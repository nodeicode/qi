# Spec Delta

## MODIFIED Requirements

### Requirement: Session gate authority is pinned

The venue-session gate MUST NOT be strategy-replaceable. The venue's session
calendar (`is_open_at` / forced-close) gates intraday delivered frames and
bounds exits regardless of any cadence the strategy's `fetch` chooses: a
strategy MUST NOT schedule around a closed market.

#### Scenario: Custom schedule cannot bypass a closed market
- **GIVEN** a strategy whose `fetch` yields a frame when the venue is closed
- **WHEN** the pipeline dispatches the intraday frame
- **THEN** the frame is skipped and exits remain bounded by the venue's
  forced-close

#### Scenario: Forced close still bounds exits
- **GIVEN** the venue declares a forced close
- **WHEN** any fetched frame would run the body
- **THEN** exits are still bounded by the venue's forced-close

### Requirement: Typed decision seam

The author-facing seam MUST be fully typed: `decide(data, portfolio)` takes a
delivered frame and a `read_only()` portfolio and returns `list[Order]`
(never `Any`). The delivered `data` is the exact payload `fetch` yielded —
never `None`; the injected portfolio is always constructed, never `None`. The
deleted node Input/Output contract does not exist on this surface.

#### Scenario: Non-advanced subscription yields an empty frame
- **GIVEN** a strategy whose `fetch` yields a frame with no new closed bar
- **WHEN** the author body reads it
- **THEN** it receives the delivered payload (an empty window when no bar
  closed), not `None`

#### Scenario: Portfolio is always present
- **GIVEN** any dispatched frame
- **WHEN** `decide` receives its arguments
- **THEN** `portfolio` is a constructed `read_only()` view of the
  venue-sourced snapshot, never `None`

### Requirement: Decisions are orders only

The author body MUST return only typed `Order` items (`decide -> list[Order]`);
an exit or reduce is an ordinary `Order` with the opposite side, author-chosen
quantity, and an optional `tag` reason. The `ExitIntent` type and the engine's
exit translation (`exit_to_order`, `_instrument_for`, the `isinstance`
dispatch in `SubmitDecisionsNode`) are gone; the pipeline forwards each
decision item to the venue's execution client as-is.

#### Scenario: Partial reduce is first-class
- **GIVEN** an open position of 10 shares
- **WHEN** the author body returns a SELL order for 4 shares
- **THEN** the fill reduces the open position to 6 shares (the portfolio's
  order-book reconciliation applies the reduce; no full-close-only path is
  consulted)

#### Scenario: Full close is an order too
- **GIVEN** an open position of 10 shares
- **WHEN** the author body returns the opposite-side order at the full open
  quantity
- **THEN** the fill closes the position and records realized PnL via the
  normal fill path

#### Scenario: Every decision is submitted as-is
- **GIVEN** the author body returns N typed Orders for a frame
- **WHEN** the frame is dispatched
- **THEN** the pipeline sends exactly those N orders to the venue execution
  client with no type branching or rewriting

#### Scenario: Seam has no union
- **GIVEN** the decision seam
- **WHEN** the author surface is inspected
- **THEN** `decide` returns `list[Order]` — no `Order | ExitIntent`, no `Any`
  items

### Requirement: Parity telemetry neutrality

The pipeline MUST accept an optional emit hook and MUST behave identically
without one. All pipeline timing MUST use the shared span primitive and each
decision record MUST be streamed the instant it is made, so backtest and live
report comparable numbers.

#### Scenario: Backtest runs without monitor
- **GIVEN** no emit hook is provided
- **WHEN** the pipeline runs in backtest
- **THEN** it produces identical decisions and emits nothing

#### Scenario: Spans recorded with hook
- **GIVEN** an emit hook is wired
- **WHEN** the pipeline runs
- **THEN** the `DECIDE` span and per-record events are recorded through the
  shared telemetry primitives
