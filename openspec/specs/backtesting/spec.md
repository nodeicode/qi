# Backtesting Specification

## Purpose

The backtest driver: inject a replay data handler over the run window, then replay that series through the shared decision pipeline with an execution client that simulates fills, producing trades, an equity curve, and performance metrics — identical decision code to live, so a backtest result is a truthful preview of the live path.

## Requirements

### Requirement: Driver loop

`Backtester.run_backtest()` MUST drive the strategy's own pipeline: build a
per-run replay data handler over the run window, inject it as the strategy's
`data`, and execute one `asyncio.run(strategy.run(venue, run_start=...))`. The
replay handler MUST load lazily from the run's loader, so the strategy's first
read pulls the window once and later reads come from the resident frame. The
venue's execution client MUST simulate fills for the orders the strategy
submits; positions still open at the end of the window MUST be forced-closed;
equity curve and metrics are computed after the run.

#### Scenario: Strategy-agnostic run
- **GIVEN** any strategy on the `StrategyBase` surface
- **WHEN** `run_backtest()` executes over its declared venue
- **THEN** the same `strategy.run` drives it — the backtester adds no strategy
  type knowledge

#### Scenario: The strategy is handed the replay handler
- **GIVEN** a backtest run
- **WHEN** the strategy's `fetch` awaits its handler's feed
- **THEN** the handler is the run's replay handler over the run window, and
  the venue holds no data

#### Scenario: Ledger records every trade
- **GIVEN** a completed backtest run
- **WHEN** its trade log is inspected
- **THEN** every simulated fill (entries and the end-of-run forced close)
  appears in the ledger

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

A backtest MUST be deterministic: same strategy, config, window, seeded bars,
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
