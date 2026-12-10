# live-trading Specification

## Purpose

Defines the live trader as a thin venue orchestrator: it resolves each declared strategy to a venue (which itself owns broker auth, data sourcing, the portfolio, ordering, and its session) and runs the shared decision engine through that venue, so a strategy's live execution is a truthful preview of its backtest across any number of venues and handlers.

## Requirements

### Requirement: Live trader resolves each strategy to a venue

The live trader MUST resolve every declared strategy to a venue by the venue id the strategy declares (`config.venue`), building one venue instance per distinct id and sharing it across all strategies that trade that id. Strategies declaring different venues MUST run concurrently in one trader without a boot-time conflict error.

#### Scenario: Strategies on the same venue share one venue instance
- **GIVEN** two strategies that both declare venue "alpaca"
- **WHEN** the trader is constructed
- **THEN** both strategies are dispatched through the same "alpaca" venue object

#### Scenario: Strategies on different venues run concurrently
- **GIVEN** a strategy declaring venue "alpaca" and another declaring a distinct registered venue id
- **WHEN** the trader is constructed and runs a tick
- **THEN** each strategy is dispatched through its own venue and neither is rejected for a conflicting declaration

### Requirement: Live trader addresses broker/data/account concerns through the venue

The live trader MUST obtain broker clients, served data, order placement, the portfolio, and the session for a strategy exclusively through that strategy's venue. It MUST NOT hold a broker object, a global data handler, a separate portfolio, or a duplicate session tracker; per-venue data sourcing and account state happen inside the venue.

#### Scenario: Data sourcing and account live behind the venue
- **GIVEN** a strategy bound to a venue
- **WHEN** the trader warms up, serves bars, evaluates the session, or persists account state
- **THEN** every one of those reads goes through the venue (its data source, portfolio, and session), never through trader-held singletons

#### Scenario: Multiple data sources are per-venue
- **GIVEN** a configuration selecting a distinct data source per venue
- **WHEN** both venues have active strategies
- **THEN** each strategy's bars are served by its own venue's data source

### Requirement: Live trader gates the tick on the venue session

The live trader MUST gate whether a strategy's tick runs on the session state of that strategy's venue (market open / entry window), using the venue session surface the decision engine also uses. It MUST NOT maintain a separate, venue-agnostic session tracker.

#### Scenario: Closed venue skips dispatch
- **GIVEN** a strategy whose venue reports the market closed at `now`
- **WHEN** the trader runs a tick at `now`
- **THEN** the strategy is not dispatched until its venue reports open

#### Scenario: Per-strategy venue session drives entry
- **GIVEN** two strategies on venues with different trading windows
- **WHEN** each runs at a time its own venue is open
- **THEN** each strategy is dispatched according to its own venue's session

### Requirement: Live trader recovers state from the venue's account access

The live trader MUST reconstruct each venue's open and settled positions and account state from that venue's account/portfolio access at boot (for a live venue, the real broker account; for backtest, the simulation ledger). The venue account access is the sole source of truth: the trader MUST NOT maintain a parallel per-strategy live-position mirror AND MUST NOT read or write a persisted local portfolio snapshot on the live decision path.

#### Scenario: Restart reconstructs positions from the account
- **GIVEN** a live venue connected to a broker account with open positions
- **WHEN** a new trader starts and accesses the venue's account
- **THEN** the venue's `Portfolio` is reconstructed from the broker account

#### Scenario: No parallel mirror or local snapshot is maintained
- **GIVEN** a running trader with open positions
- **WHEN** the trader's per-tick state is inspected and the restart path is exercised
- **THEN** the only live-position source is the venue's account access, and no `trader_state.json` / portfolio snapshot is read or written by the live trader

### Requirement: Live account/portfolio is venue-scoped

Each venue MUST derive its own account view by default, so a strategy reads its venue's account state; a cross-venue shared ledger MUST be an explicit opt-in that points several venues at one `Portfolio`. Fills a venue's execution client reconciles with the broker appear on that venue's next account reconstruction.

#### Scenario: One account view per venue by default
- **GIVEN** two venues each with active strategies and no shared-ledger override
- **WHEN** each strategy reads its account
- **THEN** each reads its own venue's derived portfolio

#### Scenario: A shared ledger across venues is an explicit opt-in
- **GIVEN** a trader configured to point multiple venues at one shared portfolio
- **WHEN** account state is read
- **THEN** all those venues expose the single combined portfolio

### Requirement: Live trader module imports are deliberate

The live trader module MUST place framework imports at module level; a function-level import is permitted only when it exists to defer a heavy or optional dependency (for example the SSM backend's boto3 or the OpenTelemetry monitor extra), and such an import MUST carry a comment stating the dependency it defers. The project's linter MUST flag any accidental function-level import.

#### Scenario: Accidental function-level imports are flagged
- **GIVEN** a change that introduces a framework import inside a function without an opt-out comment
- **WHEN** the linter runs
- **THEN** the import is reported

#### Scenario: Deliberate lazy imports stay inline and annotated
- **GIVEN** an import that exists to defer an optional dependency
- **WHEN** the module is inspected
- **THEN** the import is inline and carries a comment naming the deferred dependency
