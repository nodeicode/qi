# Strategy SDK Specification

## Purpose

How a developer authors, configures, and registers a strategy so it runs identical in backtest and live. One-file extension: a strategy is a class on the one `StrategyBase` surface, plus its own config object, plus one registry line.

## Requirements

### Requirement: Strategy execution protocol

A strategy MUST be a class on the one `StrategyBase` surface, plus its own
config object, plus one registry line. It subclasses `quant.core.StrategyBase`
(the one strategy base) and implements `fetch(venue, *, stop=None,
run_start=None)` (an async generator — the data entry, yielding one
`Delivered` frame per decision) and `decide(data, portfolio)` (the single
author body returning typed `Order`s only); `run(venue)` is inherited — the
same pipeline in backtest and live. Construction validation lives on
`StrategyBase.__init__`, which MUST reject a strategy missing `fetch`/`decide`
and one declaring an unregistered venue id — each with a readable error naming
what is missing or unknown. The 3-method contract
(`calculate_indicators`/`generate_signals`/`manage_trade`) MUST be rejected at
construction as well: a class without `decide` fails the same check.

#### Scenario: Missing method rejected at construction
- **GIVEN** a strategy class that omits `fetch` or `decide`
- **WHEN** it is constructed
- **THEN** construction raises a readable error naming what is missing

#### Scenario: Valid strategy accepted
- **GIVEN** a strategy implementing `fetch` and `decide`, declaring a
  registered venue id
- **WHEN** it is constructed
- **THEN** construction succeeds

#### Scenario: Declarative strategy satisfies the protocol
- **GIVEN** a strategy class on the `StrategyBase` surface
- **WHEN** it is used by the backtester and by a live host
- **THEN** both drive the identical `run` over the same `fetch`/`decide`

#### Scenario: Legacy 3-method strategy clearly rejected
- **GIVEN** a strategy exposing `calculate_indicators`/`generate_signals`/
  `manage_trade` and no `decide`
- **WHEN** it is constructed
- **THEN** construction raises an error naming the missing `decide`, and no
  migration shim runs

### Requirement: Config is the strategy's own object

`StrategyBase` MUST store whatever config object a strategy assigns to
`self.config` and MUST NOT read a field of it. There is no base config class,
no required field set, and no schema the base can validate against: a strategy
declares its own dataclass (its own field names and its own `__post_init__`
validation) in its own package, and only its own code reads those fields. The
base's own constructor arguments are limited to the declared venue and the
optional emit hook.

#### Scenario: Any config object is accepted
- **GIVEN** a strategy whose `config` is its own dataclass (or any other object)
- **WHEN** the base is constructed
- **THEN** construction succeeds and the object is available unchanged on
  `self.config`

#### Scenario: Bad field value fails the strategy's own validation
- **GIVEN** a strategy config that validates a field in `__post_init__`
- **WHEN** a strategy is constructed with an invalid value
- **THEN** the config's own validation raises, naming the field and the
  accepted values

#### Scenario: Unknown venue rejected at construction
- **GIVEN** a strategy declaring a venue id that is not registered
- **WHEN** the strategy is constructed
- **THEN** construction fails with a clear message listing registered ids

#### Scenario: Declarative reference config resolves
- **GIVEN** `example_equity`'s own config with
  `instruments=[EquityInstrument("SPY", venue="backtest")]` and
  `venue="backtest"`
- **WHEN** the strategy is constructed with it
- **THEN** the declared venue resolves against `quant.venue`, and construction
  succeeds

### Requirement: Strategy registry and dynamic loading

Strategies MUST be loadable by name through `get_strategy` — the built-in
registry first, then the `quant.strategies` entry-point group (a plugin
distribution registers a strategy with no SDK code changes). Unknown names
MUST raise a `ValueError` listing the available names. A registration MAY carry
a `build=` instruction (`get_builder` reads it back): the callable a host that
builds strategies it did not write follows. No SDK-shipped code path consumes
that instruction — the backtester composes through `strategy_build` and a live
host constructs its strategies itself.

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

#### Scenario: A registered builder is readable
- **GIVEN** a registration carrying a `build=` callable
- **WHEN** a host reads `get_builder(name)`
- **THEN** it receives that callable, and a registration without one returns
  `None` (the strategy constructs with no arguments)

### Requirement: One strategy base import

The SDK MUST expose exactly one strategy base: `quant.core.StrategyBase`. There
MUST be no separate subclass under `quant.strategies` to import; strategies,
tests, and docs import the base from `quant.core`.

#### Scenario: Strategy authors import one base
- **GIVEN** a strategy being authored
- **WHEN** it imports its base class
- **THEN** the import is `from quant.core import StrategyBase` and nothing
  else provides a strategy base
