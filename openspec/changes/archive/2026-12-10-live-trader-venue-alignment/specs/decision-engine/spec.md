# Spec Delta

## ADDED Requirements

### Requirement: Engine takes no portfolio input and sources it from the venue

The engine MUST NOT accept a `Portfolio` as host input. On each tick it MUST obtain the account view injected to the author body from the given venue's account/portfolio access (`venue.portfolio`, a Qi `Portfolio` derived from the venue's account state) and serve data from `venue.data_source`. A host MUST be able to run an engine for a venue that owns both account access and a data source without injecting either.

#### Scenario: Author body account comes from the venue
- **GIVEN** an engine driving a strategy through a venue that owns account access
- **WHEN** a tick is processed
- **THEN** the author body receives a read-only view of the venue-derived `Portfolio`, and no portfolio was passed to the engine

#### Scenario: Data is served from the venue
- **GIVEN** an engine driving a strategy whose venue owns a data source
- **WHEN** the ServeData step serves a subscription
- **THEN** bars come from the venue's data source

#### Scenario: Backtest parity is preserved
- **GIVEN** the backtest venue whose account access is its simulation ledger
- **WHEN** its engine processes a tick
- **THEN** the author body reads the simulation portfolio via the venue, and backtest behavior is unchanged