# Spec Delta

## MODIFIED Requirements

### Requirement: End-to-end parity proof (declarative capstone)

The change MUST ship an end-to-end parity test that drives the **same
declarative reference strategy** (`example_equity`) through the backtest venue
AND a live venue (offline, same deterministic synthetic fixture) via the one
`StrategyBase.run(venue)`, asserting: each venue's path is deterministic
across reruns; both venues run the same `fetch` + `decide` + `run` and trade;
and the recorded decisions are identical **until the first venue-reconciled
divergence** (a fill priced by the venue feed). Because the author body sizes
and evaluates risk against the injected read-only Portfolio, once fills price
differently the Portfolio — and thus later decisions — legitimately diverge;
the divergence is therefore attributable to the venue's fills, never to a
difference in the decision pipeline. This MUST upgrade
`quant/tests/backtest/test_all_primitives_parity.py` onto `StrategyBase.run`
through the two venues, and freeze the reference strategy's output to a golden
artifact a fresh run reproduces exactly.

#### Scenario: Same declarative strategy through both venues
- **GIVEN** one declarative `example_equity` and the same synthetic fixture
- **WHEN** its `run` executes through the backtest venue and through a live
  venue
- **THEN** both drive the same `StrategyBase.run` over the same frame stream,
  both record decision records and trade, and the decisions match for every
  frame before the first venue-reconciled fill diverges

#### Scenario: Each venue path is deterministic
- **GIVEN** the live path (and the backtest path)
- **WHEN** it runs twice over the same fixture
- **THEN** the records are identical for both runs

#### Scenario: Golden artifact reproduces exactly
- **GIVEN** the frozen golden artifact of the reference strategy
- **WHEN** a fresh run executes
- **THEN** the run reproduces the artifact exactly

#### Scenario: Parity failure points at a seam, not a decision
- **GIVEN** a divergence between backtest and live outcomes
- **WHEN** it is diagnosed
- **THEN** the divergence is attributable to the venue client (fills), never
  to a difference in `StrategyBase.run`
