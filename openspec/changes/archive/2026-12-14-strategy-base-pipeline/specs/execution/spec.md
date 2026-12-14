# Spec Delta

## MODIFIED Requirements

### Requirement: Executor protocol contract

Orders MUST flow through the venue's execution client: `StrategyBase._submit`
routes every returned typed `Order` to `venue.execution_client.submit(order,
*, now=..., cadence=...)`, forwarding the delivery instant and cadence so the
venue can clock/price a fill in tradable space — the fill clock is venue-owned
in backtest and live. A venue without an execution client MUST report `None`
(logged, never silently recorded as a fill). The backtest client simulates
fills; the live client routes actual orders — the two differ only at this
seam; the pipeline is decoupled from broker APIs.

#### Scenario: Engine decoupled from broker APIs
- **GIVEN** a strategy run through a venue
- **WHEN** orders are submitted
- **THEN** the pipeline only ever talks to `venue.execution_client` — no
  broker SDK type or executor object is injected separately

#### Scenario: Both environments implement the protocol
- **GIVEN** a backtest execution client and a live execution client
- **WHEN** each submits the same typed order
- **THEN** both accept the same `Order` shape over `submit`, and only the fill
  source (simulated vs broker) differs

#### Scenario: Engine never sees an executor
- **GIVEN** a dispatched frame with returned orders
- **WHEN** the pipeline submits them
- **THEN** each order reaches the venue's execution client with the frame's
  now/cadence, and the reported fill (or `None`) lands on the decision record
