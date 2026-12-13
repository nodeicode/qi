# Spec Delta

## MODIFIED Requirements

### Requirement: Live trader resolves each strategy to a venue

The live trader MUST resolve every declared strategy to a venue by the venue
id the strategy declares (`config.venue`), building one venue instance per
distinct id and sharing it across all strategies that trade that id.
Strategies declaring different venues MUST run concurrently in one trader
without a boot-time conflict error. The trader MUST NOT construct engine
objects — each strategy's `StrategyBase.run` loop operates through its venue.

#### Scenario: Strategies on the same venue share one venue instance
- **GIVEN** two strategies that both declare venue "alpaca"
- **WHEN** the trader is constructed
- **THEN** both strategies run through the same "alpaca" venue object

#### Scenario: Strategies on different venues run concurrently
- **GIVEN** a strategy declaring venue "alpaca" and another declaring a distinct registered venue id
- **WHEN** the trader is constructed and runs strategy loops
- **THEN** each strategy runs through its own venue and neither is rejected for a conflicting declaration

### Requirement: Live trader addresses broker/data/account concerns through the venue

The live trader MUST obtain broker clients, served data, order placement, the
portfolio, and the session for a strategy exclusively through that strategy's
venue. It MUST NOT hold a broker object, a global data handler, a separate
portfolio, or a duplicate session tracker; per-venue data sourcing and
account state happen inside the venue, and final order execution is the
venue's execution client.

#### Scenario: Data sourcing and account live behind the venue
- **GIVEN** a strategy bound to a venue
- **WHEN** the strategy's loop fetches data, reads account state, evaluates the session, or submits orders
- **THEN** every one of those reads goes through the venue (its data source, portfolio, and execution client), never through trader-held singletons

#### Scenario: Multiple data sources are per-venue
- **GIVEN** a configuration selecting a distinct data source per venue
- **WHEN** both venues have active strategies
- **THEN** each strategy's frames are served by its own venue's data source

### Requirement: Live trader gates the tick on the venue session

The live trader MUST gate whether a strategy's run executes on the session
state of that strategy's venue (market open / entry window), using the venue
session surface that `StrategyBase.run` also uses (`venue.is_open_at` /
`allows_entry_at`). It MUST NOT maintain a separate, venue-agnostic session
tracker; the venue's calendar is the only session authority.

#### Scenario: Closed venue skips dispatch
- **GIVEN** a strategy whose venue reports the market closed at `now`
- **WHEN** the trader would dispatch the strategy's loop at `now`
- **THEN** the strategy is not dispatched until its venue reports open

#### Scenario: Per-strategy venue session drives entry
- **GIVEN** two strategies on venues with different trading windows
- **WHEN** each runs at a time its own venue is open
- **THEN** each strategy is dispatched according to its own venue's session

### Requirement: Live trader module imports are deliberate

The live trader module MUST place framework imports at module level; a
function-level import is permitted only when it exists to defer a heavy or
optional dependency (for example the SSM backend's boto3 or the
OpenTelemetry monitor extra), and such an import MUST carry a comment stating
the dependency it defers. The project's linter MUST flag any accidental
function-level import.

#### Scenario: Accidental function-level imports are flagged
- **GIVEN** a change that introduces a framework import inside a function without an opt-out comment
- **WHEN** the linter runs
- **THEN** the import is reported

#### Scenario: Deliberate lazy imports stay inline and annotated
- **GIVEN** an import that exists to defer an optional dependency
- **WHEN** the module is inspected
- **THEN** the import is inline and carries a comment naming the deferred dependency

## ADDED Requirements

### Requirement: Live trader is a thin multi-threaded caller of strategies

The live trader MUST spawn one self-driving strategy loop per loaded strategy
(`StrategyBase.run`) and become nothing more than a supervisor over them: it
MUST start/stop loops, add and remove loops on config updates, fan the loops
out across a `ThreadPoolExecutor`/threads (one synchronous deterministic unit
per strategy; producers never run `decide`), and share only bounded per-feed
stores — never a shared cursor or mutable stream across threads. The trader
MUST NOT hold engines, drive a shared per-minute heartbeat, fetch data for
strategies, or submit orders itself: final order execution is the venue's
execution client, reached by each strategy's own `run`.

#### Scenario: Per-strategy loop is self-driving and venue-executed
- **GIVEN** a trader with one strategy on a live venue
- **WHEN** the trader starts the strategy's loop
- **THEN** the loop runs `StrategyBase.run` — which fetches at the strategy's cadence, decides, and submits orders through the venue's execution client — without trader-side engine or order plumbing

#### Scenario: Engine dict and heartbeat are absent
- **GIVEN** a running trader
- **WHEN** its surface is inspected
- **THEN** no per-strategy `TradingEngine` objects and no trader-owned per-minute heartbeat loop exist

#### Scenario: Config update adds and removes strategy loops
- **GIVEN** a config update that adds a strategy and removes another
- **WHEN** the update is applied
- **THEN** the new strategy's loop starts and the removed strategy's loop stops, without restarting unrelated loops

#### Scenario: Loops run concurrently without shared mutable cursors
- **GIVEN** several strategies running in parallel on one trader
- **WHEN** all loops are active
- **THEN** each loop is one deterministic unit sharing only bounded per-feed stores, and no strategy's cursor or mutable stream is shared across threads
