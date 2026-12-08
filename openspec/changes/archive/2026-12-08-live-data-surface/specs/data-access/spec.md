# Spec Delta

## MODIFIED Requirements

### Requirement: Live subscription streaming to buffers

On the live path, each declared subscription MUST be fulfilled by a stream
(`quant/data/ws/aggregator.py` + `quant/data/ws/streams/*`) that appends
**settled bars** (fully-formed buckets only) into the same per-subscription
`_buffers` the engine reads — no per-bar re-fetch or re-parse. Backtest
(replay of pre-loaded frames) and live (stream) MUST fulfill the same
`(instrument, datatype, cadence)` buffer with an identical typed shape, and
seed/edge semantics (seed from REST/cache on startup/pre-open, wait for the
stream edge rather than fabricating a bar) MUST apply per subscription.
Stream gaps MUST fall back to seed/edge without serving a bar newer than the
stream has closed.

The live data source MUST own the lifecycle of the stream that fulfills these
subscriptions: given the union of declared `Subscription`s (derived from the
strategy declarations by the loading layer), it derives the `(symbol, …)`
basket and the streamable interval, starts the stream, diffs against the
active stream and restarts only when the basket changes, and stops it
idempotently on shutdown. The live loop MUST NOT re-derive the stream basket
or reach into concrete stream methods — it only triggers alignment (at
startup and after a config change) and stop.

#### Scenario: Stream appends settled bars to the subscription buffer
GIVEN a live stream for a bars subscription
WHEN a minute bucket fully settles
THEN the settled bar is appended to the subscription buffer atomically and reads see it — partial bars are never served

#### Scenario: Backtest replay and live stream fulfill the same buffer
GIVEN the same `(instrument, "bars", cadence)` subscription
WHEN fulfilled on the backtest root (replay) and the live root (stream)
THEN both append the identical typed shape to the subscription buffer, and the engine feeds `decide` from that buffer in both

#### Scenario: Stream gap falls back without fabricating
GIVEN a stream gap for a subscription
WHEN a read crosses the gap on the live path
THEN the handler falls back to seed/cache or waits for the stream edge — it never serves a bar newer than the stream has closed

#### Scenario: Multiple strategies on the same basket reconcile to one stream
GIVEN two strategies both declaring SPY @ 15m
WHEN alignment runs
THEN the data source opens exactly one SPY stream (symbol-level dedup), and `get_data` for either strategy reads the same underlying store bucket

#### Scenario: Unchanged basket is a no-op
GIVEN an aligned live data source serving SPY @ 15m
WHEN alignment runs again with a subscription union that adds no new symbol or streamable interval
THEN no stream restart occurs — the diff against the active stream is empty

#### Scenario: Stop is idempotent
GIVEN a live data source with an active stream
WHEN stop is invoked twice, or once with no active stream
THEN the second invocation is a harmless no-op and reads fall back to REST/cache without error
