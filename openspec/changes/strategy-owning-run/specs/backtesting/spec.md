# Spec Delta

## MODIFIED Requirements

### Requirement: Driver loop

A single backtest driver MUST run the shared strategy path per bar over the
configured range: prefetch each feed's window once (seeding a deterministic
replay store via `BacktestDataHandler` on the `DataSourceProtocol.get_data(
feed, start, end)` data port), then replay closed bars in timeline order through
`StrategyBase.run` — the same surface the live push delivers through — so the
backtest result is a truthful preview of the live path. The driver MUST be
strategy-agnostic (driven by config + the strategy base protocol, no
strategy-specific code), MUST deliver the identical settled sequence the live
delivery would, synchronously, and MUST record each decision/fill into a
trades ledger.

#### Scenario: Strategy-agnostic run
GIVEN any strategy implementing the strategy base protocol
WHEN the driver runs over a range
THEN it executes without importing or referencing strategy internals

#### Scenario: Ledger records every trade
GIVEN a completed backtest
WHEN the trades ledger is inspected
THEN it contains one row per entry/exit decision with fill prices, quantities, and timestamps

#### Scenario: Same seam as live
GIVEN a backtest run and a live run of the same strategy
WHEN the driver replays frames in timeline order
THEN the strategy receives the same settled frames through the same `run` seam, and any difference is attributable only to the venue

#### Scenario: Replay is synchronous and deterministic
GIVEN a closed-bar timeline in the backtest
WHEN the driver feeds frames into `run`
THEN delivery is synchronous (no real asyncio scheduling interleaving, no wall-clock dependency) and reproduces identically across processes

### Requirement: Reproducibility

A backtest MUST be reproducible from the same inputs: strategy version +
config + data source + date range MUST deterministically produce the same
trades, decision record, and metrics (no dependence on wall-clock, iteration
order, or environment). The decision record produced by `StrategyBase.run` is
the determinism artifact the golden harness re-pins on. A golden-regression
fixture MUST exist for the example strategy and MUST fail CI on any drift in
the run path.

#### Scenario: Identical rerun
GIVEN the same strategy, config, data, and range
WHEN run twice in different processes
THEN trades, the run decision record, and metrics are identical

#### Scenario: Golden regression guard
GIVEN a golden fixture for `example_equity`
WHEN the backtest suite runs
THEN the example's trades/metrics match the golden within tolerance, and a decision-path change that moves them fails CI
