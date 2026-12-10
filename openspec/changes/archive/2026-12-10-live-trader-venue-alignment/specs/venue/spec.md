# Spec Delta

## ADDED Requirements

### Requirement: Venue owns broker auth

A live venue MUST own the broker **auth** used to place orders — a `clients` ledger mapping account names to broker trading clients. A strategy, engine, or trader that holds a live venue MUST obtain broker clients through that venue, never from a data handler or a separately-held ledger. A host MAY inject missing auth into a venue that has none, but the venue remains the single addressed boundary.

#### Scenario: A venue exposes its auth ledger
- **GIVEN** a strategy bound to a live venue with broker keys configured
- **WHEN** the trader needs the account for a strategy
- **THEN** it obtains the broker clients from the venue's ledger

#### Scenario: A host can inject auth into a venue without it
- **GIVEN** a venue constructed without broker clients
- **WHEN** a host wires execution for it
- **THEN** the host supplies the clients and the venue remains the boundary

### Requirement: Venue derives account state into a portfolio

A venue MUST expose **account/portfolio access**: it reads its underlying account state (real broker positions and cash for a live venue; the simulation ledger for the backtest venue) and derives a Qi `Portfolio` object from that state on demand. A strategy, engine, or trader MUST obtain the live account view through the venue's account access, not through a portfolio injected separately into the engine.

#### Scenario: Portfolio is derived from the real account
- **GIVEN** a live venue connected to a broker account with open positions and cash
- **WHEN** the account is first accessed for a tick
- **THEN** the venue reconstructs a Qi `Portfolio` reflecting those positions and cash

#### Scenario: A fill appears on the next reconstruction
- **GIVEN** a live venue whose execution client reconciled an order fill with the broker
- **WHEN** the account is next accessed
- **THEN** the constructed portfolio reflects the post-fill account state

#### Scenario: Backtest account access is the simulation ledger
- **GIVEN** the backtest venue's execution client
- **WHEN** account access is requested
- **THEN** the venue surfaces its simulation portfolio (the fill-driven ledger) as the account