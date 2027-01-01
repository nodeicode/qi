# Venue Specification

## Purpose

The venue primitive: one swappable unit that is simultaneously the "broker" and the "market session" a strategy trades through — identity, session/calendar state, account access, and execution client. Lean and DX-friendly, inspired by the venue concept in Nautilus Trader, without its framework weight. A venue serves **no market data**: each strategy owns the handlers it reads and reads them directly.

## Requirements

### Requirement: Venue as a cohesive unit

A venue MUST expose: an identity (`id`), current session/calendar state (open/close/forced-close for the trading date), account/portfolio access, the broker clients ledger a live venue trades through, and an execution client (implementing the execution interface). A strategy/engine MUST address all broker-and-session concerns through its venue object, never scraping them from scattered modules.

#### Scenario: One object serves session and broker roles
GIVEN a strategy bound to a venue
WHEN it needs open/close times, the account it trades against, or order submission
THEN it obtains them from the same venue object via its session, account, and execution surfaces

### Requirement: A venue serves no market data

A venue MUST NOT hold, expose, or dispatch to a market-data source: no market-data attribute, no `get_data` method and no data-handler registry on the venue. A strategy that reads a series MUST own the handler and read it from its own `fetch` (spec `data-access`); a backtest and a live run read the same strategy code and differ in the handler a host injects.

#### Scenario: No data surface on the venue
- **GIVEN** a constructed venue of any kind
- **WHEN** its surface is inspected for market-data access
- **THEN** no data-source attribute or read method exists, and bars are read from
the handler the strategy itself holds

#### Scenario: Venue type swappable
GIVEN a strategy declaring `AlpacaVenue` (live) and one declaring `BacktestVenue` (simulation), each host injecting its own handler into the strategy
WHEN it runs in each environment
THEN only the venue's execution client and the injected handler differ; strategy and decision code are unchanged

### Requirement: Session/calendar state

A venue MUST resolve each trading date's open, close, and forced-close window from a calendar (live: broker calendar API per date, reflecting DST, holidays, early closes; backtest: the simulation timeline). It MUST recompute on date rollover and MUST fall back to documented defaults (logged) if the calendar is unavailable.

#### Scenario: Holiday not open
GIVEN a calendar with no entry for a given date
WHEN session state is queried for that date
THEN it reports the venue closed

#### Scenario: Rollover recomputes
GIVEN venue state resolved for yesterday
WHEN queried after date rollover
THEN it refreshes open/close from the calendar for the new date

#### Scenario: Calendar unavailable falls back
GIVEN a calendar fetch failure
WHEN venue state is queried
THEN it uses documented default hours and logs the fallback rather than raising

### Requirement: Canonical timestamp convention

The decision boundary MUST use one canonical timestamp form — UTC-naive instants. Timezone-aware values MUST be confined to the venue adapter and the data handlers, and anything violating the convention MUST be refused at the boundary.

#### Scenario: Naive UTC across the boundary
GIVEN a live tick timestamp
WHEN it crosses into the decision path
THEN it is UTC-naive; timezone-aware values exist only inside venue adapter code

### Requirement: Deterministic backtest venue

The backtest venue MUST answer session state from the simulation timeline, not the host wall clock: the same simulated `now` always yields the same open/closed answer for a date, independent of when or where the run executes.

#### Scenario: Simulation decides openness
GIVEN a backtest bar timestamp on a holiday
WHEN the venue's session state is queried with that timestamp
THEN it reports closed exactly as the calendar says for that date, independent of the host wall clock

### Requirement: Venue registration and discovery

Venues MUST be registered by name (built-in `alpaca` and `backtest` defaults; the registry accepts further names) and resolved from the strategy's declared venue id. An unknown venue name MUST fail loudly with the available names listed. A registered name is a constructor, not a full configuration: the caller supplies whatever the venue needs (a live venue's broker clients, a test's calendar).

#### Scenario: Default venues by name
GIVEN a strategy declaring `alpaca` or `backtest`
WHEN the driver resolves the venue
THEN the corresponding venue is constructed, with the clients/calendar the host passes

#### Scenario: Unknown venue name rejected
GIVEN a strategy declaring an unregistered venue
WHEN it is constructed or resolved
THEN it fails with a message listing registered venue names

### Requirement: Venue takes the broker clients its host built

A live venue MUST take the broker `clients` ledger — a mapping of account names to broker trading clients — as a required constructor argument, and MUST NOT read credentials itself. When it is `None` the constructor MUST raise `ValueError` whose message says the venue is built by its host with broker clients and never authenticates on its own. Everything that trades through the venue (its execution client, a data handler reading options metadata) holds that same ledger.

#### Scenario: A venue exposes its client ledger
- **GIVEN** a host that built its broker clients from the environment
- **WHEN** it constructs a live venue with them
- **THEN** the venue exposes that ledger and every component it builds trades
  through it

#### Scenario: A venue without clients is refused
- **GIVEN** a construction call with no ledger
- **WHEN** the live venue is built
- **THEN** it raises `ValueError` naming the injected ledger as the requirement

### Requirement: Venue derives account state into a portfolio

A venue MUST expose **account/portfolio access**: it reads its underlying account state (real broker positions and cash for a live venue; the simulation ledger for the backtest venue) and derives a Qi `Portfolio` object from that state on demand. A strategy or engine MUST obtain the live account view through the venue's account access, not through a portfolio injected separately into the pipeline.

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
