# Spec Delta

## MODIFIED Requirements

### Requirement: Data source protocol

`DataSourceProtocol.get_data(subscription, start, end, *, use_cache,
adjustment)` (in `quant/venue/base.py`) MUST keep its name and its
window-read semantics — it is already the ONE lean window read over the
in-memory store that both environments share — and its first argument MUST
change from the deleted `Subscription` object to a `feed` identifier (the
`(instrument, datatype, cadence)` triple re-keyed as a single stable
identity, of which `bars` is the shipped kind). `feed` replaces the triple
as the stable key identity across buffers, the registry, and the persistent
cache. Handlers reshape in place:
`BacktestDataHandler` (`quant/backtest/backtest_data_handler.py`),
`SyntheticDataHandler` (`quant/data/synthetic_data_handler.py`), and the
live handler/cache path (`quant/data/*`).

#### Scenario: Live and backtest shapes agree
GIVEN the same `feed` and `(start, end)` window on the live root and the backtest root
WHEN `get_data` resolves that window
THEN both handlers return events with the same column names and timestamp normalization

#### Scenario: Adjustment argument tolerated
GIVEN a handler whose instrument has no corporate-action adjustments
WHEN it fulfills a `get_data` call with `adjustment="all"` requested
THEN the call succeeds and returns natural bars

### Requirement: Adjusted-bar fast path (MemBars)

The live handler MUST maintain the in-memory store keyed by `feed` instead
of (instrument, datatype, cadence) / (ticker, interval, adjustment) and
MUST keep its invariants: a bucket is appended only when fully settled,
partially formed bars are never served, the store is seeded from history
(backfill/warmup) and appended by stream producers, reads are served through
`DataSourceProtocol.get_data(feed, start, end, ...)` on the bounded per-feed
store, and the appended tail is served identically for both adjustment keys.

#### Scenario: Settled-bar guarantee
GIVEN a live minute stream for a bars feed
WHEN a bucket is still accumulating minutes
THEN reads never see that partial bar
WHEN its final minute arrives
THEN the settled bar becomes visible to reads atomically

#### Scenario: Fast-path coverage
GIVEN a seeded store covering a feed's decision window
WHEN `get_data` requests that window
THEN the handler answers from the in-memory store without disk or network access

#### Scenario: Fast-path miss falls back
GIVEN a request window not covered by the in-memory store
WHEN `get_data` requests it
THEN the handler falls back to cache/REST and logs the miss

### Requirement: Seed and edge semantics

The live handler MUST define how the in-memory store answers pre-open and
startup requests per feed (seed from REST/backfill, edge-wait for the
session-open bar before falling back) and MUST NOT serve a bar newer than
the live stream has closed. The seed boundary
(`seed_end = end_dt + cadence`) MUST hold per feed so a pre-open warmup never
truncates freshly banked decision bars.

#### Scenario: Pre-open first asks served from seeds
GIVEN a pre-open fetch for a feed's bar not yet streamed
WHEN the handler answers
THEN it serves the seeded history or waits for the stream edge rather than fabricating a bar

#### Scenario: Pre-open seed never truncates the decision edge
GIVEN a pre-open backfill for a feed
WHEN the first decision bars are banked
THEN the seed tags the store through the next decision bar and the stream supplies the edge

### Requirement: Persistent cache

The live handler MUST cache fetched history to disk keyed by the feed's span
(superseding ticker/interval and subscription keys) and serve cached windows
without re-fetching when `use_cache` is true. Cache reads MUST be
byte-stable with respect to the fetch one would otherwise perform. Cache
writes MUST be idempotent and convergent; payloads MAY be compressed.

#### Scenario: Second fetch hits cache
GIVEN a feed span already fetched once
WHEN requested again with `use_cache=True`
THEN no network call occurs and the returned frame equals the first fetch

#### Scenario: Cache keyed by subscription span
GIVEN a bars feed over a span
WHEN fetched twice
THEN both fetches resolve to the same cache entry keyed by the feed's span (the `feed` identity is a rename of the subscription span key)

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
source MUST declare the feeds it offers and be discovered by that capability
(`feed` replaces the `(instrument, datatype, cadence)` offer key). An
unknown data-source name MUST fail configuration loudly with available names
listed.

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
GIVEN a data source declaring bars offers for specific feeds
WHEN the port enumerates sources for a feed
THEN it finds the source by its typed offers

### Requirement: Data-source conformance across environments

A data source is only trustworthy for research-to-live parity if it passes
the data-port conformance suite, which MUST run the `get_data(feed, start,
end)` contract invariants against both the backtest and live roots (same
column shape, timestamp normalization, settled-bar semantics). Qi's shipped
defaults pass by construction; a custom handler MUST pass the suite to be
treated as parity-safe.

#### Scenario: Conforming custom handler accepted
GIVEN a custom data source that satisfies the fetch fulfillment contract
WHEN its conformance suite runs against both roots
THEN it passes and may back paper/live runs with the same shape guarantees

#### Scenario: Violating handler fails loudly
GIVEN a custom data source that mis-handles the fetch contract or returns inconsistent shapes
WHEN its conformance suite runs
THEN it fails loudly rather than silently risking backtest/live drift

### Requirement: Backtest views

The backtest handler MUST fulfill `get_data` reads by replaying pre-loaded
frames: `Backtester._prefetch_data` seeds the per-feed store once through the
data port; the per-frame loop consumes the store through
`DataSourceProtocol.get_data(feed, start, end, ...)` — no re-parse, no
re-fetch per frame. Requests MUST be served by index lookup into the
pre-loaded frame within the handler's valid range; out-of-range requests MUST
return empty results, not raise.

#### Scenario: Fast slice of preloaded frame
GIVEN a backtest run over a loaded feed
WHEN a `get_data` window is requested
THEN the handler returns the window from the pre-loaded store without re-parsing source data

#### Scenario: Pre-loaded frames replay without re-parse
GIVEN a backtest run over a declared bars feed
WHEN frames are consumed per bar
THEN they come from the pre-loaded store and no per-bar data fetch/parse occurs

#### Scenario: Empty view does not raise
GIVEN a backtest bar outside the pre-loaded window
WHEN the loop requests it
THEN an empty result is returned and the loop proceeds without raising

## ADDED Requirements

### Requirement: Exact-bytes fetch contract

`DataSourceProtocol.get_data(feed, start, end, ...)` MUST be a deterministic
window read: for a fixed `(now, venue, store-state)`, the same
`(feed, start, end)` MUST return identical bytes on every call, independent
of prior reads and of any concurrent stream push. The call MUST return the
closed settled range within `[start, end]` for the feed and MUST NOT
synthesize a bar the store has not settled; an out-of-range or empty window
MUST return an empty result, not raise.

#### Scenario: Fetch is repeatable
GIVEN a fixed store state and `(feed, start, end)` window
WHEN `get_data` is called twice with no intervening store mutation
THEN both calls return byte-identical results

#### Scenario: Fetch is independent of concurrent push
GIVEN a stream concurrently appending to the same feed's store
WHEN a `get_data` for a settled window executes during that push
THEN it returns exactly the settled bytes at that instant — never a partial bar — and repeats for any identical `(now, venue, store-state)`

#### Scenario: Empty window returns empty
GIVEN a window outside the store's settled range for a feed
WHEN `get_data` resolves it
THEN an empty result is returned and the caller proceeds without error

### Requirement: Bounded-store memory safety

The per-feed in-memory store MUST be memory-safe under concurrent producers
and consumers. The store MUST be a capped ring per feed whose capacity never
grows unbounded as a stream pushes settled bars (oldest evicted); settled-bar
appends MUST be atomic so a consumer never observes a partially formed bar;
producers and consumers MUST share no mutable state — a producer appends a
fully formed, immutable bar and a consumer reads settled slices only.

#### Scenario: Store is capped
GIVEN a stream pushing continuously into a feed's store
WHEN the readable ring reaches capacity
THEN the oldest settled bars are evicted and memory use stays bounded, and reads always see a contiguous settled window

#### Scenario: Atomic append under concurrent read
GIVEN a consumer reading a feed's store while a producer appends a settled bar
WHEN the append is in progress
THEN the consumer observes either the pre-append state or the fully appended settled bar — never a partially formed bar

#### Scenario: Producers and consumers share no mutable state
GIVEN a producer appending to a feed's store and a consumer reading it
WHEN they run concurrently
THEN the producer mutates only its own appending reference and the consumer reads only immutable settled slices, with no shared mutable buffer

## REMOVED Requirements

### Requirement: Live subscription streaming to buffers

**Reason**: The subscription-serving stream surface is replaced by the
bounded per-feed store + the strategy-owned fetch/decide pub/sub: live reads
are lean `get_data(feed, start, end)` window reads over a bounded per-feed
settled-bar store, and the strategy's `fetch` owns cadence and data choice.
The `Subscription`/`Datatype` surface is deleted, so per-`(instrument,
datatype, cadence)` stream buffers on the decision path no longer exist.

**Migration**: Stream paths (`quant/data/ws/aggregator.py` +
`quant/data/ws/streams/*`) become warm/backfill-only producers that push
settled bars into the bounded per-feed store; the store is seeded/backfilled
and append-only. Strategies request windows via
`DataSourceProtocol.get_data(feed, start, end, ...)` and receive settled
frames through their `fetch` entry; the `(instrument, datatype, cadence)`
keying is replaced by `feed` (a rename of the same identity). The live loop
no longer re-derives the stream basket from declared subscriptions per tick
— the basket derives from the strategy feed declaration at startup and
config change.
