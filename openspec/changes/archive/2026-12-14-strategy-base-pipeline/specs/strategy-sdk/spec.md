# Spec Delta

## MODIFIED Requirements

### Requirement: Strategy execution protocol

A strategy MUST be a class on the one `StrategyBase` surface, plus a config
subclass, plus one registry line. It subclasses `quant.core.StrategyBase`
(the one strategy base) and implements `fetch(venue, *, stop=None,
run_start=None)` (an async generator — the data entry, yielding one
`Delivered` frame per decision) and `decide(data, portfolio)` (the single
author body returning typed `Order`s only); `run(venue)` is inherited — the
same pipeline in backtest and live. `TradingEngine.__init__` does not exist to
inspect methods: validation lives on `StrategyBase.__init__`, which MUST stop
accepting a strategy missing `fetch`/`decide`, a non-`BaseStrategyConfig`
config, or an unregistered venue id — each rejected with a readable error
naming what is missing. The 3-method contract
(`calculate_indicators`/`generate_signals`/`manage_trade`) MUST be rejected at
load with no migration shim.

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

### Requirement: Strategy registry and dynamic loading

Strategies MUST be loadable by name through `get_strategy` — the built-in
registry first, then the `quant.strategies` entry-point group (a plugin
distribution registers a strategy with no SDK code changes). Unknown names
MUST raise a `ValueError` listing the available names.

#### Scenario: Built-in strategy loads by name
- **GIVEN** the built-in reference strategy
- **WHEN** `get_strategy("example_equity")` resolves it
- **THEN** the registered class is returned

#### Scenario: Unknown name errors
- **GIVEN** a strategy name that is neither built-in nor an installed entry
  point
- **WHEN** `get_strategy` resolves it
- **THEN** a `ValueError` lists the available names

#### Scenario: Strategy from an entry point loads
- **GIVEN** a plugin distribution registering a strategy under the
  `quant.strategies` entry-point group
- **WHEN** `get_strategy` resolves its name
- **THEN** the plugin class is loaded lazily from the entry point

#### Scenario: Reference strategy loads through the new loader
- **GIVEN** the live strategy loader with a config naming the reference
  strategy
- **WHEN** it loads for a registered client
- **THEN** an instance stamped with the live identity (name, env, client) is
  returned

## ADDED Requirements

### Requirement: One strategy base import

The SDK MUST expose exactly one strategy base: `quant.core.StrategyBase`. There
MUST be no separate subclass under `quant.strategies` to import; strategies,
tests, and docs import the base from `quant.core`.

#### Scenario: Strategy authors import one base
- **GIVEN** a strategy being authored
- **WHEN** it imports its base class
- **THEN** the import is `from quant.core import StrategyBase` and nothing
  else provides a strategy base
