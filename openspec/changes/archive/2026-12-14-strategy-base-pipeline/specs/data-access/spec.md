# Spec Delta

## ADDED Requirements

### Requirement: Settled item types and the natural venue data surface

The SDK MUST ship, additively, `SettledBar` / `SettledQuote` /
`SettledSeriesPoint` item types and a natural surface (`venue.subscribe`
and point reads `venue.get_data`/`venue.get_quote`) alongside the shipped
subscription-keyed seam. Strategies MUST read bars through the venue —
`BaseVenue.get_data` proxies to the venue-owned handler — never by reaching
into a data handler directly. The shipped subscription identity is unchanged.

#### Scenario: A strategy reads bars through the venue
- **GIVEN** a strategy whose `fetch` reads a bar window
- **WHEN** it calls `venue.get_data(subscription, start, end)`
- **THEN** bars are served by the venue-owned data source and the same call
  shape works in backtest and live
