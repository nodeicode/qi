# Spec Delta

## MODIFIED Requirements

### Requirement: Strategy execution protocol

A strategy MUST be one class — `StrategyBase` (home: `quant.core` per the
strategy-primitive decision) — exposing a `fetch(now, venue)` data entry, a
single author body `decide(data, portfolio) -> list[Order]`, and a
`run(venue, source)` loop inherited from the base. `fetch` MUST publish the
data frames the strategy's decision needs at the strategy's OWN cadence into
a per-strategy asyncio pub/sub queue (in live the method owns its cadence —
e.g. 15m bars or any data shape); `decide` MUST be the one decision function
over typed data events + the read-only Portfolio, returning typed `Order`s
built through `quant.order.make_order`. `run` MUST own the whole pipeline:
subscribe/feed the queue, gate on the venue session, consume each frame
through `decide`, and submit the returned `Order`s to the venue's execution
client. There is NO separate trading engine object. `StrategyBase`
construction MUST validate the declarative surface — callable `fetch` and
`decide`, resolvable declarations — and reject a strategy missing any with a
readable error naming what is missing. The 3-method contract
(`calculate_indicators`/`generate_signals` with string
`Signal`/`Confidence`/`Reason` columns/`manage_trade`), the `Subscription`
type, and `ExitIntent` MUST NOT appear on this surface.

#### Scenario: Missing method rejected at construction
GIVEN a strategy class that omits `fetch` or `decide` or has unresolvable declarations
WHEN a `StrategyBase` is constructed with it
THEN construction raises a readable error naming what is missing

#### Scenario: Valid strategy accepted
GIVEN a strategy implementing the fetch/decide/run surface with resolvable declarations
WHEN a `StrategyBase` is constructed with it
THEN construction succeeds and the strategy is callable through the shared run loop

#### Scenario: Declarative strategy satisfies the protocol
GIVEN a strategy implementing the fetch/decide/run surface
WHEN the SDK checks it against the base
THEN it satisfies construction-time checks with all declarations resolvable

#### Scenario: Legacy 3-method strategy clearly rejected
GIVEN a strategy exposing only `calculate_indicators`/`generate_signals`/`manage_trade`
WHEN it is loaded or constructed
THEN it is clearly rejected as legacy (no silent migration, no partial behavior)

### Requirement: Config validation

`BaseStrategyConfig` MUST carry declarative fields and be validated at
construction: `instruments: list[Instrument]`, `venue: str`, and the
strategy's feed/cadence declaration that its `fetch` entry consumes — there
is no `Subscription` type (the subscription-serving model was removed) and no
`node_bodies`/`data_adapters` (engine-node declarations, deleted with the
engine). The framework risk/execution fields (`INITIAL_CAPITAL`,
`MAX_CONCURRENT_POSITIONS`, `STOP_LOSS_PERCENT`, `TAKE_PROFIT_PERCENT`,
`USE_TRAIL_LOSS`, `MAX_HOLDING_MINUTES`, `MIN_SIGNAL_CONFIDENCE`,
`BASE_SLIPPAGE_FACTOR`, `PRE_LOAD_DAYS`, `DATA_DELAY`) stay available to the
author body. Validation MUST reject an unknown venue/strategy **at
construction** and fail an invalid config or unresolvable declaration naming
the offending field — never silently at decision time.

#### Scenario: Wrong config type rejected
GIVEN a strategy whose `config` is not a `BaseStrategyConfig` instance
WHEN a `StrategyBase` is constructed with it
THEN construction raises a `TypeError` explaining the config contract

#### Scenario: Bad field value fails construction
GIVEN a config subclass that validates a field (e.g. cadence in an allowed set)
WHEN a strategy is constructed with an invalid value
THEN construction raises a validation error naming the field and the accepted values

#### Scenario: Unknown venue rejected at construction
GIVEN a strategy declaring a venue id that is not registered
WHEN the strategy/config is constructed
THEN construction fails with a clear message

#### Scenario: Declarative reference config resolves
GIVEN the canonical reference config for `example_equity`:
`instruments=[EquityInstrument(symbol="SPY", venue="backtest", price_precision=2, lot_size=1)]`,
a feed/cadence declaration consumed by `fetch` (a declared `Feed`),
`venue="backtest"`, plus framework fields `initial_capital=100_000.0`,
`max_concurrent_positions=1`, `pre_load_days=60`
WHEN the strategy/config is constructed
THEN the instruments resolve against the data port and `quant.venue`, and construction succeeds

#### Scenario: Unknown strategy rejected at construction
GIVEN a loader request for an unregistered strategy
WHEN it is loaded
THEN construction fails loudly

### Requirement: Strategy registry and dynamic loading

`quant/strategies/__init__.py` MUST keep its shape — `STRATEGY_REGISTRY`,
`get_strategy`, `_entry_point_strategy`, `_available_strategies`, the
`quant.strategies` entry-point group — with `STRATEGY_REGISTRY` resolved to
the rewritten fetch/decide `example_equity` and loading validating
declarations. `quant/live/strategy_loader.py` MUST keep its per-(strategy,
client) loop, constructing through the `StrategyBase` validation and
assigning `name`/`env`/`client_name`/venue. Unknown names raise a
`ValueError` listing available names; a live config naming an unknown
strategy is rejected at load time without stopping other strategies.

#### Scenario: Built-in strategy loads by name
GIVEN the SDK is installed with the rewritten `example_equity`
WHEN `get_strategy("example_equity")` is called
THEN the fetch/decide strategy class is returned with resolvable declarations

#### Scenario: Unknown name errors
GIVEN no strategy named `nope` is registered
WHEN `get_strategy("nope")` is called
THEN a `ValueError` is raised naming the unknown strategy

#### Scenario: Strategy from an entry point loads
GIVEN another distribution registers a strategy under the SDK's strategy entry-point group
WHEN `get_strategy("<that-name>")` is called
THEN the entry-point strategy class is returned without SDK code changes

#### Scenario: Reference strategy loads through the new loader
GIVEN the rewritten `example_equity`
WHEN loaded through `quant.live.strategy_loader` / the backtest loader
THEN it constructs through `StrategyBase` validation with stamped instance identity fields and resolvable declarations
