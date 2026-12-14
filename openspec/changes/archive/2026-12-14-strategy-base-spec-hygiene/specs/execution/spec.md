# Spec Delta

## MODIFIED Requirements

### Requirement: Venue resolved from the strategy declaration

The driver (backtester on the backtest root; trader on the live root) MUST
resolve `config.venue` (a registered venue id) to a `Venue` instance wired
with its `data_source` and `execution_client` (`quant/venue/base.py` +
`quant/venue/_registry.py`), and hand it to `StrategyBase.run(venue)`.
Backtest resolves the backtest venue (deterministic fills); live resolves the
registered live venue (broker-bound). An unknown venue id MUST fail
construction loudly.

#### Scenario: Backtest resolves the backtest venue
- **GIVEN** a strategy declaring `venue="backtest"`
- **WHEN** the backtester constructs the run
- **THEN** it resolves the backtest venue (deterministic simulated fills) and
  drives `StrategyBase.run` with it

#### Scenario: Live resolves the registered live venue
- **GIVEN** a strategy declaring a registered live venue id
- **WHEN** the trader constructs the run
- **THEN** it resolves that venue's execution client (broker-bound, gated) and
  drives `StrategyBase.run` with the venue

#### Scenario: Unknown venue id rejected
- **GIVEN** a strategy declaring a venue id that is not registered
- **WHEN** the driver resolves it
- **THEN** construction fails loudly with the available venue ids

### Requirement: Parity contract

Backtest and live MUST agree on decision-relevant semantics: both run the
identical `StrategyBase.run` over the same delivered frame stream, interpret
the same typed events and orders, and share the same position schema. Where
fills legitimately differ (slippage, partial fills), the divergence MUST be
attributable to the venue's execution client, not to decisions, and
observable (reported) rather than silent.

#### Scenario: Divergence attributable to execution
- **GIVEN** a divergence between backtest and live outcomes
- **WHEN** the parity test diagnoses it
- **THEN** the divergence is attributed to the execution client's fills, not
  to `StrategyBase.run`

#### Scenario: Only the venue differs
- **GIVEN** the same strategy driven by both venues
- **WHEN** decisions are compared
- **THEN** the decision records are identical up to the fills the venues price
  differently, and the pipeline path itself differs nowhere else
