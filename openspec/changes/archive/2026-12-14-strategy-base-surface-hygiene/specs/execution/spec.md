# Spec Delta

## MODIFIED Requirements

### Requirement: Orders carry a passive add-on channel

`Order` MUST carry an optional `addon_data` dictionary (JSON-serializable,
defaulting to empty) as a passive channel for venue-defined structure (e.g.
composite leg definitions, net-price semantics). The contents MUST round-trip
verbatim through the canonical order schema, and MUST NOT be interpreted by
the pipeline, portfolio, or the deterministic decision record; standard
single-instrument execution never sets it.

#### Scenario: Addon data round-trips byte-identically
- **GIVEN** an order carrying a venue-defined addon_data payload
- **WHEN** it is serialized and deserialized through the canonical order
  schema
- **THEN** the round-tripped order equals the original including the payload

#### Scenario: Default empty for standard single-instrument orders
- **GIVEN** an order built for standard single-instrument execution
- **WHEN** it is serialized and deserialized
- **THEN** the order round-trips unchanged with an empty add-on channel, and
  the decision record is identical with or without the payload
