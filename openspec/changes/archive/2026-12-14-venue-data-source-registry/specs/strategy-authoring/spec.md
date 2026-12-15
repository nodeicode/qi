# Spec Delta

## MODIFIED Requirements

### Requirement: fetch is the strategy's data entry

`fetch(venue, *, stop=None, run_start=None)` MUST be an async generator that
reads data through the venue and yields one `Delivered` frame per decision:
it reads windows via the venue's data source (`venue.get_data(subscription,
start, end)`) and never reaches into a data handler directly or polls a
clock; producers own timing. `run_start` bounds a backtest's delivery to the
run window.

#### Scenario: Decisions are fetch-driven
- **GIVEN** a strategy whose `fetch` yields one frame per closed bar
- **WHEN** its `run` executes
- **THEN** `decide` is called exactly once per yielded frame and the records
  match the fetched frames in order