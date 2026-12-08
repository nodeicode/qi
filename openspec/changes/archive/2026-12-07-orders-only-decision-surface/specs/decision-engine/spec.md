# Spec Delta

## MODIFIED Requirements

### Requirement: Fixed-size position and manage contracts

The engine MUST call a single author body (`decide(events, portfolio)`) with
stable contracts over typed data: manage steps consume only closed data of
the declared cadence and the author evaluates the portfolio's existing open
positions for exits — returning (since decisions are orders only) an
opposite-side `Order` at the author-chosen quantity, never a separate exit
type. The author reads the framework risk fields
(`STOP_LOSS_PERCENT`/`TAKE_PROFIT_PERCENT`/`MAX_HOLDING_MINUTES`/
`USE_TRAIL_LOSS`) from its config to drive those exits, features are the
author's own computation, CLOSED positions (`quant/portfolio/*`
`PositionState`) are never managed, and a pre-fill bar never triggers an
exit. Author body errors MUST fail that tick loudly (logged + monitored),
not silently.

#### Scenario: Manage receives injected indicators
GIVEN a strategy declaring its manage-cadence subscription
WHEN the manage step is invoked
THEN the passed events contain the closed bars of that cadence from `self._buffers` and the portfolio holds the open positions — the author computes its own features and evaluates exits, `evaluate_manage_exit` is gone

#### Scenario: Strategy error is loud and contained
GIVEN the author body raises during processing
WHEN the engine processes a tick
THEN the error is logged and surfaced through telemetry, and unrelated strategies continue

#### Scenario: Closed position not managed
GIVEN a position whose state machine is CLOSED
WHEN the manage step runs
THEN it is skipped

#### Scenario: Manage exit requires the fill to be dated
GIVEN a backtest position whose fill time is after the manage frame end
WHEN managed
THEN no exit fires before the fill is dated

## ADDED Requirements

### Requirement: Decisions are orders only

The author body MUST return only typed `Order` items (`decide ->
list[Order]`); an exit or reduce is an ordinary `Order` with the opposite
side, author-chosen quantity, and an optional `tag` reason. The
`ExitIntent` type and the engine's exit translation (`exit_to_order`,
`_instrument_for`, the `isinstance` dispatch in `SubmitDecisionsNode`)
MUST be removed; the submit node forwards each decision item to the venue
as-is.

#### Scenario: Partial reduce is first-class
GIVEN an open position of 10 shares
WHEN the author body returns a SELL order for 4 shares
THEN the fill reduces the open position to 6 shares (the portfolio's
order-book reconciliation applies the reduce; no full-close-only path is
consulted)

#### Scenario: Full close is an order too
GIVEN an open position of 10 shares
WHEN the author body returns the opposite-side order at the full open quantity
THEN the fill closes the position and records realized PnL via the normal fill path

#### Scenario: Every decision is submitted as-is
GIVEN the author body returns N typed Orders for a tick
WHEN the tick is processed
THEN the submit node sends exactly those N orders to the venue execution
client with no type branching or rewriting

#### Scenario: Seam has no union
GIVEN the decision seam
WHEN the author surface is inspected
THEN `decide` returns `list[Order]` — no `Order | ExitIntent`, no `Any`
items (the typing contract from the node-pipeline change is completed)
