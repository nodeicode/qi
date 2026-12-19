# Data Access Specification

## Purpose

The data layer both environments share: one `DataSourceProtocol` implemented by a live handler (Alpaca or Databento: REST + persistent cache + in-memory fast path) and a backtest handler (read-only views of preloaded frames), so decisions read identical-shaped data in research and production. `bars` is the decision datatype; `quotes`, `spreads`, `option_chain`, and `order_book` are the research/execution inputs carried by the same typed subscription surface.

## Requirements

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

### Requirement: Data source protocol

`DataSourceProtocol.get_historical_data(ticker, start, end, interval,
...)` MUST be replaced by a subscription surface keyed by
`(instrument, datatype, cadence)` that a strategy declares and the port
fulfills in both environments; `bars` is the shipped datatype. Handlers
reshape in place: `BacktestDataHandler`
(`quant/backtest/backtest_data_handler.py`), `SyntheticDataHandler`
(`quant/data/synthetic_data_handler.py`), and the live handler/cache path
(`quant/data/*`).

#### Scenario: Live and backtest shapes agree
GIVEN the same `(instrument, "bars", cadence)` subscription on the live root and the backtest root
WHEN it is resolved
THEN both handlers return events with the same column names and timestamp normalization

#### Scenario: Adjustment argument tolerated
GIVEN a handler whose instrument has no corporate-action adjustments
WHEN it fulfills a bars subscription with `adjustment="all"` requested
THEN the call succeeds and returns natural bars

### Requirement: Adjusted-bar fast path (MemBars)

The live handler MUST maintain the in-memory store keyed by
`(instrument, datatype, cadence)` instead of (ticker, interval, adjustment)
and MUST keep its invariants: a bucket is appended only when fully settled,
partially formed bars are never served, the store is seeded from history and
appended from the live stream, and the appended tail is served identically
for both adjustment keys.

#### Scenario: Settled-bar guarantee
GIVEN a live minute stream for a bars subscription
WHEN a bucket is still accumulating minutes
THEN reads never see that partial bar
WHEN its final minute arrives
THEN the settled bar becomes visible to reads atomically

#### Scenario: Fast-path coverage
GIVEN a seeded store covering a subscription's decision window
WHEN the engine requests that window
THEN the handler answers from the in-memory store without disk or network access

#### Scenario: Fast-path miss falls back
GIVEN a request window not covered by the in-memory store
WHEN the engine requests it
THEN the handler falls back to cache/REST and logs the miss

### Requirement: Seed and edge semantics

The live handler MUST define how the in-memory store answers pre-open and
startup requests (seed from REST, edge-wait for the session-open bar before
falling back) per subscription, and MUST NOT serve a bar newer than the live
stream has closed. The seed boundary (`seed_end = end_dt + cadence`) MUST
hold per subscription so a pre-open warmup never truncates freshly banked
decision bars.

#### Scenario: Pre-open first asks served from seeds
GIVEN a pre-open request for a subscription's bar not yet streamed
WHEN the handler answers
THEN it serves the seeded history or waits for the stream edge rather than fabricating a bar

#### Scenario: Pre-open seed never truncates the decision edge
GIVEN a pre-open warmup for a subscription
WHEN the first decision bars are banked
THEN the seed tags the buffer through the next decision bar and the stream supplies the edge

### Requirement: Persistent cache

The live handler MUST cache fetched history to disk keyed by the
subscription's instrument/datatype/cadence span (superseding ticker/interval
keys) and serve cached windows without re-fetching when `use_cache` is true.
Cache reads MUST be byte-stable with respect to the fetch one would
otherwise perform. Cache writes MUST be idempotent and convergent;
payloads MAY be compressed.

#### Scenario: Second fetch hits cache
GIVEN a subscription span already fetched once
WHEN requested again with `use_cache=True`
THEN no network call occurs and the returned frame equals the first fetch

#### Scenario: Cache keyed by subscription span
GIVEN a bars subscription over a span
WHEN fetched twice
THEN both fetches resolve to the same cache entry keyed by instrument/datatype/cadence

#### Scenario: Warm re-run writes nothing
GIVEN a span fully cached with `data` coverage
WHEN the same span is committed again
THEN no new partition file is written, no file is deleted, and the catalog
tracks the same active files as before

#### Scenario: Partial window grows without duplication
GIVEN a day partition cached for the first half of a session
WHEN the second half is fetched and committed
THEN the cache gains the second half's rows, the superseded generation is
reclaimed, and no duplicate copy of the first half's rows remains on disk

#### Scenario: Superseded generation reclaimed
GIVEN a commit that replaces an earlier generation of a partition
WHEN the commit completes
THEN the superseded file is removed from disk and the catalog no longer
references it, so total disk usage equals the active set

#### Scenario: Compressed payload reads back identically
GIVEN a partition stored with a compression codec
WHEN a range read covers it
THEN the returned rows equal the rows a decompressed store would return
byte-for-byte

### Requirement: Data-source registration and discovery

Data sources MUST be registerable by name (built-in backtest and live
handlers; entry-point group `quant.datasources` for extras) and resolved
from strategy/runtime config, as the sibling of the strategy registry. A
source MUST declare the `(instrument, datatype, cadence)` subscriptions it
offers and be discovered by that capability. An unknown data-source name
MUST fail configuration loudly with available names listed.

#### Scenario: Data source resolved by name
GIVEN config naming a registered data source
WHEN the runtime resolves it
THEN the corresponding handler is constructed with the configured parameters

#### Scenario: External data source via entry point
GIVEN another distribution registers a data source under `quant.datasources`
WHEN `get_datasource("<that-name>")` is called
THEN the entry-point handler is returned without SDK code changes

#### Scenario: Unknown data source rejected
GIVEN config naming an unregistered data source
WHEN the runtime resolves it
THEN configuration fails with a message listing registered names

#### Scenario: Custom source discovered by its offers
GIVEN a data source declaring bars offers for specific instruments/cadences
WHEN the port enumerates sources for a subscription
THEN it finds the source by its typed offers

### Requirement: Data-source conformance across environments

A data source is only trustworthy for research-to-live parity if it passes
the data-port conformance suite, which MUST run the typed offer/fulfillment
contract invariants against both the backtest and live roots (same column
shape, timestamp normalization, settled-bar semantics). Qi's shipped defaults
pass by construction; a custom handler MUST pass the suite to be treated as
parity-safe.

#### Scenario: Conforming custom handler accepted
GIVEN a custom data source that satisfies the typed fulfillment contract
WHEN its conformance suite runs against both roots
THEN it passes and may back paper/live runs with the same shape guarantees

#### Scenario: Violating handler fails loudly
GIVEN a custom data source that mis-handles the fulfillment contract or returns inconsistent shapes
WHEN its conformance suite runs
THEN it fails loudly rather than silently risking backtest/live drift

### Requirement: Backtest views

The backtest handler MUST fulfill subscriptions by replaying pre-loaded
frames on the event stream (`Backtester._prefetch_data` feeds subscription
buffers once; the per-bar loop consumes the buffer — no re-parse, no
re-fetch per bar). Requests MUST be served by index lookup into the
pre-loaded frame within the handler's valid range; out-of-range requests
MUST return empty streams, not raise.

#### Scenario: Fast slice of preloaded frame
GIVEN a backtest run over a loaded subscription
WHEN a subscription window is requested
THEN the handler returns the window from the pre-loaded buffer without re-parsing source data

#### Scenario: Pre-loaded frames replay without re-parse
GIVEN a backtest run over a declared bars subscription
WHEN bars are consumed per bar
THEN they come from the pre-loaded buffer on the event stream and no per-bar data fetch/parse occurs

#### Scenario: Empty view does not raise
GIVEN a backtest bar outside the pre-loaded window
WHEN the loop requests it
THEN an empty stream is returned and the loop proceeds without raising

### Requirement: Cache location resolution

The persistent cache root MUST resolve to one machine-level, user-writable
directory shared by all checkouts of the SDK on a machine: a `QI_CACHE_DIR`
environment variable overrides, then a platform default (`~/.qi/cache/` on
POSIX, `%LOCALAPPDATA%/qi/cache` on Windows), and the default MUST NOT be
inside a repository checkout. A handler-level `cache_dir` argument MUST
override resolution. An absent root MUST degrade to the fetch-on-miss path.

#### Scenario: Checkouts share one cache
GIVEN two checkouts of the SDK on one machine with no `QI_CACHE_DIR`
WHEN the first fetches and caches a span and the second fetches the same
span with `use_cache=True`
THEN the second resolves to the same disk cache entry, performs no network
call, and returns identical rows

#### Scenario: Env override wins
GIVEN `QI_CACHE_DIR` set to a directory
WHEN a handler constructs without an explicit `cache_dir`
THEN the cache root is the `QI_CACHE_DIR` directory

#### Scenario: No repo-local default
GIVEN default resolution with no env override
WHEN a handler constructs and caches data
THEN no cache file is created inside the repository checkout

#### Scenario: Explicit root respected
GIVEN a handler constructed with an explicit `cache_dir`
WHEN it caches data
THEN the data lands in the explicit directory regardless of env/default
resolution

#### Scenario: Missing root self-heals
GIVEN an empty cache root with no cached entries
WHEN a fetch occurs with `use_cache=True`
THEN the data is fetched from the provider, served, and cached for the next
request

### Requirement: Cache concurrency

A cached catalog MUST support many concurrent readers alongside a writer:
reads MUST be lock-free and observe only fully published data; writes MUST
serialize behind one write lock per catalog and publish atomically.
Reading MUST NOT require any special open mode — every read validates
coverage at call time and a consumer becomes a writer only via a write
method. Constructor side-effects MUST be safe concurrently with a writer
and MUST never remove an in-flight temp file.

#### Scenario: Read during write observes committed data only
GIVEN a writer publishing a new generation of a partition
WHEN a reader concurrently requests a range covering it
THEN the reader returns only the previously committed data or the fully
published new data — never a partial file or a temp file

#### Scenario: Concurrent writers serialize
GIVEN two threads committing different spans to the same cache object
WHEN both commit without external synchronization
THEN the commits are serialized by the write lock, both complete, and the
catalog remains consistent and readable afterwards

#### Scenario: Reads need no special open mode
GIVEN a consumer that only calls read and coverage methods on a cache
object for an absent catalog
WHEN it requests a range
THEN it receives a miss result and no writer side-effects have run

#### Scenario: Cleanup never removes an in-flight temp file
GIVEN a writer has created a tmp file and not yet renamed it
WHEN a temp-file cleanup pass runs concurrently
THEN the in-flight tmp file is left in place and the publish completes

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

### Requirement: Extended market-data datatypes

The data port MUST fulfill `quotes`, `spreads`, `option_chain`, and
`order_book` subscriptions in addition to `bars`, and every provider MUST
return the canonical shape for the requested datatype: `QUOTE_COLUMNS` (with
a tz-naive-UTC `DatetimeIndex`), `ORDER_BOOK_COLUMNS` (long side/level rows),
`OPTION_CHAIN_COLUMNS` (one row per contract with a canonical `Timestamp`),
and the leg-priced spread quote. A spread MUST be representable as explicit
legs (`SpreadSpec`) and priced from each leg's best bid/ask without lookahead.
A provider MUST declare its capabilities and MUST raise `DataCapabilityError`
for a datatype/instrument combination it cannot publish rather than returning
an empty or differently-shaped frame. Databento routing MUST be derived from
the typed instrument: futures and options on futures use the futures dataset,
equity options use the options dataset, continuous contracts use continuous
symbology, and option chains use the parent symbol. Futures and futures-option
bars MUST NOT be filtered by the US-equity regular-hours mask.

#### Scenario: Quotes return the canonical shape
GIVEN a `quotes` subscription for an instrument the provider covers
WHEN the handler fulfills it
THEN the frame has exactly `QUOTE_COLUMNS` and a tz-naive-UTC index

#### Scenario: Option chain preserves contract identity
GIVEN an option-chain query for an underlying
WHEN the handler returns the chain
THEN each row carries the underlying, contract symbol, expiration, strike, and
option type, and unpublished fields are NaN rather than missing columns

#### Scenario: Order book is long side/level rows
GIVEN an order-book subscription with a depth the provider supports
WHEN the handler fulfills it
THEN the frame has `ORDER_BOOK_COLUMNS` rows keyed by timestamp, with one row
per side and level, and unsupported depth raises `DataCapabilityError`

#### Scenario: Spread is priced from its legs
GIVEN a `SpreadSpec` with long and short legs
WHEN the handler composes its quote
THEN selling the spread uses long-leg bids and short-leg asks, buying uses
long-leg asks and short-leg bids, and no row is emitted before every leg has
printed

#### Scenario: Futures are routed without the equity session mask
GIVEN a continuous futures subscription on Databento
WHEN bars are requested for a 24-hour session
THEN the futures dataset and continuous symbology are used and extended-hours
bars are retained

#### Scenario: Unsupported capability fails loudly
GIVEN an Alpaca order-book request with depth greater than one
WHEN the handler fulfills it
THEN it raises `DataCapabilityError` rather than returning a one-level frame
