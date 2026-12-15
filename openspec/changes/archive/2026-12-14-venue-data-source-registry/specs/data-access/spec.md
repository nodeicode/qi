# Spec Delta

## REMOVED Requirements

### Requirement: Settled item types and the natural venue data surface

## ADDED Requirements

### Requirement: Venue data reads dispatch to a registered data source

The venue MUST own a data-source registry keyed by datatype value: the bars
root attaches via `data_source` (construction or the host attach-after
pattern) and additional datatypes attach through
`add_data_source(datatype, source)`. A strategy MUST read bars through the
venue — `venue.get_data(subscription, start, end)` is the one
subscription-keyed read, dispatching to the source registered for the
subscription's datatype and raising a readable error when no source serves
that datatype (a missing data root is a wiring bug, never a silently empty
frame). The shipped subscription identity is unchanged; there is no separate
natural surface.

#### Scenario: A strategy reads bars through the venue
- **GIVEN** a strategy whose `fetch` reads a bar window
- **WHEN** it calls `venue.get_data(subscription, start, end)`
- **THEN** bars are served by the venue-owned data source registered for the
  subscription's datatype, and the same call shape works in backtest and live

#### Scenario: An unserved datatype fails loudly
- **GIVEN** a venue with no source attached for a subscription's datatype
- **WHEN** a strategy reads that subscription
- **THEN** `venue.get_data` raises a readable error naming the datatype, and no
  empty frame is returned