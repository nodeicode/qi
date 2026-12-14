# Spec Delta

## MODIFIED Requirements

### Requirement: Venue is the order seam

The strategy MUST build typed `Order`s through
`quant.order.make_order(instrument, side, qty, ...)` and return them from
`decide(data, portfolio)`; the pipeline MUST submit them to the strategy's
declared venue's execution client. Fill reporting from the venue MUST feed the
Portfolio the strategy reads, and the strategy MUST NOT talk to a broker
client directly.

#### Scenario: Order built on the instrument and submitted to the venue
- **GIVEN** the author body decides to act
- **WHEN** `decide` returns
- **THEN** the order is built via `quant.order.make_order(instrument, ...)`
  and submitted by `StrategyBase` to the declared venue's execution client

#### Scenario: Fill reporting feeds the portfolio
- **GIVEN** a venue fill for a submitted order
- **WHEN** the fill is reported
- **THEN** the Portfolio the strategy reads reflects the fill (open exposure
  grows; filled quantity updates the position schema)

#### Scenario: No broker client in the strategy
- **GIVEN** an author body
- **WHEN** it inspects its imports and attributes
- **THEN** it holds only the venue id/declaration and typed seams — no broker
  SDK object is reachable
