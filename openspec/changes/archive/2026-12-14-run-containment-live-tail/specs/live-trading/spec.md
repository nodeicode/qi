# Spec Delta

## MODIFIED Requirements

### Requirement: One worker thread per strategy runs strategy.run

The trader MUST supervise one `asyncio.run(strategy.run(venue, stop=...))` per
strategy in its own daemon worker thread — the strategy's own `fetch` loop
drives its cadence; there is no shared engine tick. Because a live `fetch`
delivers the bars it can serve and returns when caught up (it MUST NOT replay
the served history or block waiting for the next bar), the worker MUST
re-invoke `run` until the stop event is set, with a bounded wait between passes
so a caught-up tail cannot spin. A live `fetch` MUST start at the newest closed
bar on a fresh boot and at a strategy-held watermark afterwards, so each pass
picks up only newly closed bars and never decides the same bar twice. The
supervisor loop only polls the config backend and sleeps; a worker that dies
MUST log loudly and is not silently restarted.

A venue id that cannot be constructed as a live venue MUST fail at boot with an
actionable message naming the fix, never a bare constructor error.

#### Scenario: Strategies drive themselves
- **GIVEN** a trader with two strategies
- **WHEN** it starts
- **THEN** one worker thread per strategy runs `strategy.run(venue,
  stop=...)`, re-invoking it until stopped, and stopping the trader sets each
  worker's stop event and joins it

#### Scenario: A live pass delivers only newly closed bars
- **GIVEN** a live data source holding a long bar history
- **WHEN** the strategy's `fetch` runs for the first time and again after a new
  bar closes
- **THEN** the first pass starts at the newest closed bar (not the history) and
  the second pass delivers only bars past the watermark

#### Scenario: A non-live venue id fails with an actionable message
- **GIVEN** a strategy config declaring a venue id that is not a live venue
- **WHEN** the trader builds its venues
- **THEN** boot fails with a message naming the constraint and the fix, not a
  bare constructor `TypeError`
