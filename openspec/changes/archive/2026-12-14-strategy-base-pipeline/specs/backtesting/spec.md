# Spec Delta

## MODIFIED Requirements

### Requirement: Driver loop

`Backtester.run_backtest()` MUST drive the strategy's own pipeline: prefetch
each declared subscription's windows, seed a per-run handler into the backtest
venue, and execute one `asyncio.run(strategy.run(venue, run_start=...))`. The
venue's execution client MUST simulate fills for the orders the strategy
submits; positions still open at the end of the window MUST be forced-closed;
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
