# Spec Delta

## MODIFIED Requirements

### Requirement: Declarative strategy surface

A new strategy base (e.g. `quant/strategies/base.py`) MUST provide the
declarative surface: `name`, `config: BaseStrategyConfig` with declarative
fields (`instruments`, `subscriptions`, `venue`), and a single author body
`decide(events, portfolio) -> list[Order]` where `Order` is the typed
`quant.order.Order` built through `make_order`. `decide` MUST be the one
decision function: it generates entries from the delivered events AND
evaluates the portfolio's open positions for exits — an exit is an
opposite-side `Order` sized by the author from the open position, not a
separate `ExitIntent` type (no `ExitIntent` exists on this surface). A
bar-driven strategy MUST construct with resolvable declarations the engine
can drive; the 3-method contracted
(`calculate_indicators`/`generate_signals`/`manage_trade`) and its signal
strings MUST NOT appear on this surface.

#### Scenario: Bar-driven strategy constructs and resolves
GIVEN a strategy declaring an equity instrument, a bars subscription, and a venue
WHEN it is constructed
THEN the declarations resolve against the data port and `quant/venue`, and `decide` is callable over bars events

#### Scenario: Decision body runs over typed data
GIVEN a bars event delivered to the author body
WHEN `decide` evaluates
THEN it reads typed bars (adjusted only) plus the injected `portfolio`, and returns typed `Order`s — no exit-intent type, no signal-string protocol

#### Scenario: Decide evaluates existing positions for exits
GIVEN the injected `portfolio` holding open positions for this strategy
WHEN `decide` runs
THEN it evaluates those positions (entry price, qty, exposure, holding time) over manage-cadence data and may return opposite-side `Order`s sized at any fraction of the open quantity — this is the `manage_trade`/`evaluate_manage_exit` role folded into `decide`

#### Scenario: Exit intent closes a position on manage-cadence data
GIVEN an open position and its manage-cadence bars
WHEN the author body returns an opposite-side `Order` to close or reduce it
THEN the engine routes the order to the venue — no engine-side `evaluate_manage_exit`/`manage_trade` machinery, and no exit-intent type, is invoked

#### Scenario: Exit intent is gone from the surface
GIVEN a strategy body written for the previous `ExitIntent` contract
WHEN its `decide` is inspected
THEN `ExitIntent` is absent from the strategy base and the protocol — exits and reduces are `Order`s only

## ADDED Requirements

### Requirement: Partial reduce via the portfolio order book

The injected portfolio MUST reconcile fills into positions as an order
book: an opposing fill reduces the open quantity (partial) or closes it
(full), and a same-direction fill adjusts it. The engine MUST NOT translate
or reshape decision items before submission — the venue execution client
applies each returned `Order`'s fill to the portfolio, which does the
reconciliation. This is what makes partial reduce first-class: the author
picks the quantity, the book does the rest.

#### Scenario: Trim a position
GIVEN an open position of 10 units
WHEN the author body returns an opposite-side order for 4 units
THEN the portfolio books a reduce to 6 open units with partial realized PnL on the closed portion

#### Scenario: Close a position
GIVEN an open position of 10 units
WHEN the author body returns an opposite-side order for 10 units
THEN the portfolio books a close to 0 open units with full realized PnL and a trade-log entry

#### Scenario: Overshoot reconciles as a flip
GIVEN an open position of 10 units
WHEN the author body returns an opposite-side order for 15 units
THEN the fill closes the 10 and the residual 5 opens a position on the opposite side (existing fill/submit reconciliation semantics)
