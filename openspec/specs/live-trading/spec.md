# live-trading Specification

## Purpose

Defines what the SDK does — and deliberately does not do — for a live run. Qi
ships the shared decision pipeline and its primitives; the process that trades
is a **host** that embeds them. The SDK therefore contains no supervisor, no
strategy loader and no configuration poller: a live run is one
`asyncio.run(strategy.run(venue, stop=...))` invoked by the host, so a
strategy's live execution stays a truthful preview of its backtest.

## Requirements

### Requirement: Qi ships no live runtime

The SDK MUST NOT ship a process supervisor, a strategy loader, or a
configuration poller. Running a live strategy MUST be the host's own code: it
builds the broker clients, constructs the venue and the strategy's data
handler, constructs the strategy, and drives
`asyncio.run(strategy.run(venue, stop=...))` in a loop it controls. A shipped
example MAY demonstrate that recipe; it MUST NOT be importable SDK surface and
nothing in the SDK may depend on it.

#### Scenario: The SDK exposes no supervisor
- **GIVEN** the installed `quant` distribution
- **WHEN** its importable modules are inspected
- **THEN** no module constructs or supervises a strategy run loop, and no
  module polls a configuration backend

#### Scenario: A host runs the strategy itself
- **GIVEN** a host with broker clients, a venue and a strategy holding its
  handler
- **WHEN** it calls `asyncio.run(strategy.run(venue, stop=event))`
- **THEN** the strategy's own `fetch` drives every decision, and the host owns
  the loop, the stop event, and the restart of a returned pass

### Requirement: The venue takes an injected clients ledger

`AlpacaVenue` MUST require the broker `clients` ledger from its caller. When it
is `None` the constructor MUST raise `ValueError` whose message says the venue
is constructed by its host with broker clients and never reads credentials
itself. The venue MUST NOT read credential environment variables.

#### Scenario: A venue without clients fails loudly
- **GIVEN** a construction call with `clients=None`
- **WHEN** `AlpacaVenue` is built
- **THEN** it raises `ValueError` naming injected clients as the requirement

#### Scenario: Injected clients are what the venue trades through
- **GIVEN** a clients ledger the host built
- **WHEN** the venue is constructed with it
- **THEN** the venue's account access and execution client use that ledger,
  and no credential is read anywhere in the SDK

### Requirement: The host composes the strategy with the handlers it reads

A strategy MUST hold the data handlers it reads from construction on, injected
through its own constructor. The SDK MUST NOT attach a handler to a constructed
instance and MUST NOT hand a data handler to the venue — a venue serves no data.
A strategy that reads but was constructed without a handler raises its own
clear error from `fetch`.

#### Scenario: Handlers arrive at construction
- **GIVEN** a host that built a broker-backed bar handler
- **WHEN** it constructs the strategy with `bars=handler`
- **THEN** `fetch` reads that handler, and the venue holds no handler at all

### Requirement: Live account state is the venue's account access

The venue's account access is the sole source of truth for live positions and
cash: it reconstructs a Qi `Portfolio` from the broker account
(`venue.reconstruct_portfolio()`), memoized per tick. No persisted local
portfolio snapshot is read or written on the live path, and there is no
parallel per-strategy live-position mirror.

#### Scenario: Restart reconstructs positions from the account
- **GIVEN** a broker account with open positions
- **WHEN** a fresh process reads the venue's account
- **THEN** the venue's `Portfolio` is reconstructed from the broker account

### Requirement: The session gate lives in the pipeline

`StrategyBase._session_allows` gates each delivered frame on the venue's session
calendar (`venue.is_open_at`), bypassed for daily-or-longer cadences. There is
no separate `MarketSchedule`.

#### Scenario: Closed venue skips dispatch
- **GIVEN** a venue whose session is closed
- **WHEN** an intraday frame is delivered
- **THEN** the frame produces no decision record

### Requirement: The host owns configuration, auth and telemetry wiring

The SDK MUST NOT provide a configuration backend, a credential loader or an
implicit telemetry setup. A running strategy's config object is its own, and
the host is what reads a store (a file, a secret manager) and applies values to
it. Credentials are read only by the host that builds the broker clients. The
host calls `quant.monitor.configure_telemetry(...)` once and hands the returned
hook (or `None`) to the strategies it runs; with no exporter configured there
is no hook and every span is a no-op.

#### Scenario: Config is applied by the host
- **GIVEN** a deployment that keeps its settings in a file or a secret store
- **WHEN** a value changes
- **THEN** the host reads it and sets it on the running strategy's own config
  object; no SDK module polls or caches configuration

#### Scenario: Telemetry is wired once by the host
- **GIVEN** a host that calls `configure_telemetry` before starting its loop
- **WHEN** the strategies emit spans and records
- **THEN** those rows reach the configured exporter, and a host that configures
  nothing gets `None` and runs unobserved at no cost

### Requirement: Parity is pinned by an in-test host

The shipped test suite MUST drive a broker-backed live run with no keys and no
network — a mocked broker plus a small in-test host — and MUST assert that two
identically seeded runs produce the same decisions, the same broker orders, and
the same portfolio derived from the account.

#### Scenario: Two runs agree
- **GIVEN** a mocked broker and deterministic bars
- **WHEN** the in-test host runs the strategy twice
- **THEN** the decision transcript, the broker's submitted orders and the
  venue-derived portfolio are identical
