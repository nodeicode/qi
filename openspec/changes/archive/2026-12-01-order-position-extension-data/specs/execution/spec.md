# Spec Delta

## ADDED Requirements

### Requirement: Orders carry a passive add-on channel

`Order` MUST carry an optional `addon_data` dictionary (JSON-serializable,
defaulting to empty) as a passive channel for venue-defined structure (e.g.
composite leg definitions, net-price semantics). The contents MUST round-trip
verbatim through the canonical order schema, and MUST NOT be interpreted by
the engine, portfolio, or decision transcript; standard single-instrument
execution never sets it.

#### Scenario: Addon data round-trips byte-identically
GIVEN an order carrying a venue-defined addon_data payload
WHEN it is serialized and deserialized through the canonical order schema
THEN the round-tripped order equals the original including the payload

#### Scenario: Default empty for standard single-instrument orders
GIVEN an order built for standard single-instrument execution
WHEN it is serialized and deserialized
THEN the order round-trips unchanged with an empty add-on channel, and the
decision transcript is identical with or without the payload

### Requirement: Venue-owned fill style for composite orders

The venue's execution client MUST own how a multi-leg or composite order is
filled per venue+asset: one fill per instrument (per-leg style), or one fill
on a synthetic key at a net price (collapse style), with the same style applied
in backtest and live. Fills may carry venue-defined addon_data; the choice MUST
NOT require portfolio or engine changes. A venue that introduces a synthetic
key MUST resolve its price lookups through its own data source.

#### Scenario: Both fill styles settle in the common ledger
GIVEN a composite order filled per-leg and the same order collapsed to one
synthetic-net fill
WHEN both fill the same strategy portfolio
THEN the ledger books either style with equal aggregate cash and PnL, with no
engine or portfolio change

#### Scenario: Style is constant across environments
GIVEN a venue with a backtest and a live execution client for the same asset
WHEN each reports fills for the same composite order
THEN both report the same fill style (per-leg or collapsed), differing only in
fill prices

#### Scenario: Synthetic keys price through the venue's data source
GIVEN a venue that collapsed an order onto a synthetic key
WHEN the portfolio prices that position from the pricing source
THEN the venue's data source resolves a mark for the synthetic key, and the
position is priced rather than silently skipped
