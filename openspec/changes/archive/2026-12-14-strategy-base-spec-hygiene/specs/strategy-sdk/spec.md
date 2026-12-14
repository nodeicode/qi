# Spec Delta

## MODIFIED Requirements

### Requirement: Strategy execution protocol

A strategy MUST be a class on the one `StrategyBase` surface, plus a config
subclass, plus one registry line. It subclasses `quant.core.StrategyBase`
(the one strategy base) and implements `fetch(venue, *, stop=None,
run_start=None)` (an async generator — the data entry, yielding one
`Delivered` frame per decision) and `decide(data, portfolio)` (the single
author body returning typed `Order`s only); `run(venue)` is inherited — the
same pipeline in backtest and live. Construction validation lives on
`StrategyBase.__init__`, which MUST reject a strategy missing
`fetch`/`decide`, carrying a non-`BaseStrategyConfig` config, or declaring an
unregistered venue id — each with a readable error naming what is missing. The
3-method contract (`calculate_indicators`/`generate_signals`/`manage_trade`)
MUST be rejected at load with no migration shim.

#### Scenario: Missing method rejected at construction
- **GIVEN** a strategy class that omits `fetch` or `decide`
- **WHEN** it is constructed
- **THEN** construction raises a readable error naming what is missing

#### Scenario: Valid strategy accepted
- **GIVEN** a strategy implementing `fetch` and `decide` with a
  `BaseStrategyConfig` and a registered venue id
- **WHEN** it is constructed
- **THEN** construction succeeds

#### Scenario: Declarative strategy satisfies the protocol
- **GIVEN** a strategy class on the `StrategyBase` surface
- **WHEN** it is used by the backtester and the live trader
- **THEN** both drive the identical `run` over the same `fetch`/`decide`

#### Scenario: Legacy 3-method strategy clearly rejected
- **GIVEN** a strategy exposing `calculate_indicators`/`generate_signals`/
  `manage_trade` and no `decide`
- **WHEN** it is loaded by the live strategy loader
- **THEN** loading rejects it with a readable error and no migration shim runs

### Requirement: Config validation

`BaseStrategyConfig` MUST carry the declarative fields
(`instruments`, `venue`) and keep the framework risk/execution fields
(`INITIAL_CAPITAL`, `MAX_CONCURRENT_POSITIONS`, `STOP_LOSS_PERCENT`,
`TAKE_PROFIT_PERCENT`, `USE_TRAIL_LOSS`, `MAX_HOLDING_MINUTES`,
`MIN_SIGNAL_CONFIDENCE`, `BASE_SLIPPAGE_FACTOR`, `PRE_LOAD_DAYS`,
`DATA_DELAY`) available to the author body; the engine-driven maps
(`node_bodies`, `data_adapters`) MUST NOT exist on this surface. Validation
MUST reject an unknown venue/strategy **at construction** and fail an invalid
config or unresolvable declaration naming the offending field — never
silently at decision time.

#### Scenario: Wrong config type rejected
- **GIVEN** a strategy whose `config` is not a `BaseStrategyConfig` instance
- **WHEN** the `StrategyBase` is constructed with it
- **THEN** construction raises a `TypeError` explaining the config contract

#### Scenario: Bad field value fails construction
- **GIVEN** a config subclass that validates a field (e.g. cadence in an
  allowed set)
- **WHEN** a strategy is constructed with an invalid value
- **THEN** construction raises a validation error naming the field and the
  accepted values

#### Scenario: Unknown venue rejected at construction
- **GIVEN** a strategy declaring a venue id that is not registered
- **WHEN** the strategy/config is constructed
- **THEN** construction fails with a clear message

#### Scenario: Declarative reference config resolves
- **GIVEN** the canonical reference config for `example_equity`:
  `instruments=[EquityInstrument("SPY", venue="backtest")]`,
  `venue="backtest"`, plus the framework fields (`INITIAL_CAPITAL`,
  `MAX_CONCURRENT_POSITIONS`, `PRE_LOAD_DAYS`)
- **WHEN** the strategy/config is constructed
- **THEN** the instruments and venue resolve against `quant.venue`, and
  construction succeeds

#### Scenario: Unknown strategy rejected at construction
- **GIVEN** a loader request for an unregistered strategy
- **WHEN** it is loaded
- **THEN** construction fails loudly
