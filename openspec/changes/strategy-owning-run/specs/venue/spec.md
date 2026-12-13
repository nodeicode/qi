# Spec Delta

## MODIFIED Requirements

### Requirement: Venue as a cohesive unit

A venue MUST expose: an identity (`id`), current session/calendar state
(open/close/forced-close for the trading date), a market-data source
(implementing the data port `DataSourceProtocol.get_data(feed, start, end,
...)` over a bounded per-feed store), and an execution client (implementing
the execution interface). The venue is the **final order-execution authority**:
`StrategyBase.run` passes each returned typed `Order` to
`venue.execution_client.submit` and the venue reports fills back into the
Portfolio. For live data, the venue MUST own/expose the live data provider so
the strategy's `fetch` pulls through the venue. A strategy run MUST address
all broker-and-session concerns through its venue object, never scraping them
from scattered modules.

#### Scenario: One object serves session and broker roles
GIVEN a strategy bound to a venue
WHEN its run needs open/close times, historical frames, or order submission
THEN it obtains them from the same venue object via its session, data, and execution surfaces

#### Scenario: Venue type swappable
GIVEN a strategy configured with `AlpacaVenue` (live) and with `BacktestVenue` (simulation)
WHEN it runs in each environment
THEN only the venue differs; strategy and decision code are unchanged

#### Scenario: Venue executes the strategies' orders
GIVEN a strategy whose `run` returns typed Orders
WHEN `run` submits them
THEN the venue's execution client is the authority that fills/rejects each order and reports the result back to the Portfolio

### Requirement: Venue derives account state into a portfolio

A venue MUST expose **account/portfolio access**: it reads its underlying
account state (real broker positions and cash for a live venue; the
simulation ledger for the backtest venue) and derives a Qi `Portfolio` object
from that state on demand. `StrategyBase.run` MUST obtain the live account
view through the venue's account access and inject it read-only into
`decide`, not through a portfolio injected separately into a run/host.

#### Scenario: Portfolio is derived from the real account
- **GIVEN** a live venue connected to a broker account with open positions and cash
- **WHEN** the account is first accessed for a run
- **THEN** the venue reconstructs a Qi `Portfolio` reflecting those positions and cash

#### Scenario: A fill appears on the next reconstruction
- **GIVEN** a live venue whose execution client reconciled an order fill with the broker
- **WHEN** the account is next accessed
- **THEN** the constructed portfolio reflects the post-fill account state

#### Scenario: Backtest account access is the simulation ledger
- **GIVEN** the backtest venue's execution client
- **WHEN** account access is requested
- **THEN** the venue surfaces its simulation portfolio (the fill-driven ledger) as the account
