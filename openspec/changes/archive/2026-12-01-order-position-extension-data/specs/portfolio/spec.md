# Spec Delta

## ADDED Requirements

### Requirement: Passive add-on data on fills and positions

Fills and positions MUST carry an optional `addon_data` dictionary
(JSON-serializable, defaulting to empty) as a passive attributive channel: a
position created from a fill MUST inherit that fill's add-on data, and the data
MUST round-trip verbatim through snapshots, recovery, and position round-trips.
Portfolio aggregation and equity/PnL metrics MUST NOT read add-on data — the
same fills with or without it MUST produce identical portfolio math.

#### Scenario: Position inherits the opening fill's add-on data
GIVEN a fill carrying add-on data
WHEN the portfolio opens a position from it
THEN the position carries the identical add-on data

#### Scenario: Ledger math is indifferent to add-on data
GIVEN two identical fill streams, one with add-on data populated and one empty
WHEN portfolio equity, realized, and unrealized PnL are computed for each
THEN the results are bit-identical on both the backtest and live roots

#### Scenario: Add-on data round-trips verbatim
GIVEN a position carrying add-on data
WHEN it is snapshotted, recovered, and passed through the canonical position
representation
THEN the add-on data is identical at every step
