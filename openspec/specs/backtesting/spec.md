# Backtesting Specification

## Purpose

The backtest driver: build the run's per-role replay handlers, construct the
strategy with them through `strategy_build`, then let the strategy's `fetch`
read from them through the shared decision pipeline with an execution client that
simulates fills, producing trades, an equity curve, and performance metrics —
identical decision code to live, so a backtest result is a truthful preview of
the live path.

## Requirements

### Requirement: Driver loop

`Backtester.run_backtest()` MUST drive the strategy's own pipeline: build one
per-run replay handler per data role over the run's data handlers and window,
construct the strategy with them through `strategy_build` (the caller's
composition of the strategy), wire the backtest venue's execution client, and
execute one
`asyncio.run(strategy.run(venue, run_start=...))`. Nothing is declared up front:
the strategy names its series at each read and the replay handler loads it
lazily. The execution client MUST simulate fills for the orders the strategy
submits; positions still open at the end of the window MUST be force-closed;
equity curve and metrics are computed after the run.

#### Scenario: Strategy-agnostic run
- **GIVEN** any strategy on the `StrategyBase` surface
- **WHEN** `run_backtest()` executes over its declared venue
- **THEN** the same `strategy.run` drives it — the backtester adds no strategy
  type knowledge

#### Scenario: Ledger records every trade
- **GIVEN** a completed backtest run
- **WHEN** its trade log is inspected
- **THEN** every simulated fill (entries and the end-of-run forced close)
  appears in the ledger

### Requirement: Driver arguments

`Backtester(strategy_or_None, start_date, end_date, ticker, *, initial_capital,
preload_days, data_delay, slippage, strategy_build, data_handlers,
data_handler, portfolio, venue, verbose)` MUST be the constructor surface: the
run window and ticker positionally, and everything else keyword-only. The
driver MUST NOT take a strategy config — a strategy owns its config, and a
value the run needs (starting capital, pre-load days, feed delay, slippage
factor) is passed as the driver's own knob by the caller. Passing neither a
strategy instance nor a `strategy_build` callable MUST raise, because the run
has nothing to drive.

#### Scenario: No strategy config argument
- **GIVEN** a strategy with its own config object
- **WHEN** a backtest is constructed
- **THEN** the driver receives only the four run knobs plus its composition
  arguments, and reads no field of the strategy's config

#### Scenario: A run with no strategy fails loudly
- **GIVEN** neither a strategy instance nor a `strategy_build` callable
- **WHEN** `Backtester(...)` is constructed
- **THEN** it raises a `ValueError` naming both accepted forms

#### Scenario: Role handlers are injected by name
- **GIVEN** a strategy that reads more than one data role
- **WHEN** the run is constructed with `data_handlers={"bars": …, "quotes": …}`
- **THEN** each handler is wrapped in a replay handler and offered to the
  strategy under that role name through `strategy_build`

### Requirement: Equity curve and metrics

The driver MUST produce an equity curve from realized fills and MUST compute standard performance metrics (returns, risk-adjusted measures, drawdown) plus per-reason trade statistics. Metrics MUST be derived from the same ledger the live side reports from, so research numbers are computed the same way as monitor numbers.

#### Scenario: Equity curve from fills only
GIVEN a backtest with entries and exits
WHEN the equity curve is computed
THEN values change only when fills occur

#### Scenario: Reason statistics
GIVEN a backtest with exits tagged by reason
WHEN statistics are computed
THEN exit reasons are aggregated (counts, returns per reason)

### Requirement: Reproducibility

A backtest MUST be deterministic: same strategy (including its own config),
window, seeded bars,
and venue behavior → identical `records` and identical equity curve, on any
machine. `run_start` MUST trim delivery to the run window so pre-load bars
serve lookback only and never pollute records.

#### Scenario: Identical rerun
- **GIVEN** two machines running the same synthetic backtest
- **WHEN** both finish
- **THEN** records, trade log, and equity curve are byte-identical

#### Scenario: Golden regression guard
- **GIVEN** the shipped golden fixtures
- **WHEN** the reference strategy backtests
- **THEN** the golden records and equity are reproduced exactly

### Requirement: Research-to-live reckoning

The backtest MUST report the same per-bar ledger fields the live monitor emits (signal id, entry/exit, reason, fills) so shadow comparisons are possible. It MUST NOT silently diverge in column meaning between environments.

#### Scenario: Shadow-comparable output
GIVEN a backtest ledger and a live monitor feed for the same strategy
WHEN both are exported
THEN the shared fields have the same names and semantics
