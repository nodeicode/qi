# Spec Delta

## MODIFIED Requirements

### Requirement: Live orders through venue-bound clients

The live path MUST reshape `LiveExecutor`/`UnifiedExecutor`
(`quant/live/executors/*`) and the `trader.py` loop into the live venue's
execution client: order submission is gated (venue session state + strategy
gates), fills and partial fills are tracked into the position schema, and
failures surface as errors rather than silent no-ops. No strategy talks to a
broker client directly.

The live venue's execution client MUST OWN the reconciliation of a submitted
order's outcome from the broker's async order surface (status, filled
quantity, average price) into a `FillReport`, including partial fills and
offline-stub fallback. The live loop MUST NOT define or inject broker-order
parsing; it only routes the execution client's reported fill back into the
portfolio.

#### Scenario: Gated submission
GIVEN a typed order from the author body
WHEN the live venue client is about to submit
THEN it verifies gates (e.g. market open, entry window) before placing the order

#### Scenario: Partial fill tracked
GIVEN a live order that fills partially
WHEN the venue client reconciles
THEN remaining quantity and status are tracked and reported in the position schema, and the Portfolio the strategy reads reflects the fill

#### Scenario: Partial fill reconciled by the execution client
GIVEN a live order that reports `filled_qty` less than `qty` from the broker
WHEN the execution client reconciles the submitted order
THEN it reports the partial fill (filled quantity, remaining quantity, average
price) via the same `FillReport` shape the engine and portfolio consume

#### Scenario: Offline client falls back to a full fill
GIVEN a stub/offline broker client with no usable order-status string
WHEN the execution client reconciles the submitted order
THEN it reports a full fill at the resolved price rather than inventing a
partial-fill split

#### Scenario: Live loop carries no broker parsing
GIVEN a trading run
WHEN the live loop submits an order and receives its fill
THEN the loop never inspects raw broker fields (`qty`, `filled_qty`,
`filled_avg_price`) — reconciliation is the execution client's job
