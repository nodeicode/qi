# Data Access Specification

## Purpose

The data layer both environments read from: a strategy owns the concrete handler its host injects — a broker-backed live handler (live bar stream + persistent cache + in-memory store) or a replay handler over the run window — and calls it in two shapes: `feed` pushes one decision frame per settled bar, `get_data` pulls a research window. Both answer with the same canonical bar shape and the same closed-bar rule, so a decision reads identical bars in research, backtest, and production.

## Requirements

### Requirement: Each handler is concrete; there is no shared data interface

A data handler MUST be a concrete source, not an implementation of a shared
data protocol. There MUST be no cross-cutting data protocol, no declared
subscription type, no stream/bar/datatype abstraction shared across handlers:
a strategy calls whatever the handler its host injected offers. The shipped
handlers (`AlpacaDataHandler`, `BacktestDataHandler`,
`SyntheticDataHandler`) MUST each expose the same two surfaces over their own
series — `feed` for decisions and `get_data` for research reads — and each
MUST declare the `kinds` it can answer.

Data MUST live in the data leaf (`quant.data`); a venue MUST NOT hold, attach,
dispatch to, or expose a market-data source.

#### Scenario: No shared data protocol exists
- **GIVEN** the shipped handler modules and their public exports
- **WHEN** the data surface is inspected
- **THEN** no protocol class, subscription type, or stream/datatype
  abstraction is exported, and each handler is used by its concrete methods

#### Scenario: An unserved kind fails loudly
- **GIVEN** a handler whose `kinds` do not include the requested kind
- **WHEN** `feed` or `get_data` is called with that kind
- **THEN** the call raises a readable error naming the kinds the handler serves
  instead of returning an empty series

#### Scenario: The venue serves no data
- **GIVEN** any constructed venue
- **WHEN** its attributes and methods are inspected
- **THEN** it exposes identity, session/calendar, account access, and an
  execution client only — no data source, no data read

### Requirement: Decision delivery is a push feed

A handler MUST offer
`feed(instrument, kind, cadence, *, lookback=None, since=None)`, an async
iterator of `(frame, stamp)` pairs. Items MUST arrive in ascending time order,
one per settled bar. `stamp` MUST be the event's decision instant — the
settled bar's open stamp, the instant the session gate and the fill clock key
on — and `frame` MUST be the handler's own closed slice of
`[closed - lookback, closed]`, where `closed` is the last fully closed bar as
of that stamp, so the frame's right edge MAY trail the stamp and MAY even
precede it.

The first item MUST already carry the trailing window a consumer would
otherwise warm up with, so a consumer needs no separate history read. A frame
MAY be empty (an event preceding every bar the handler holds); a consumer MUST
NOT assume it can index into one. Waiting MUST be the handler's job: the live
handler hands a frame over when its stream banks a settled bucket, and the
replay handlers hand over bars they already hold. Nothing on the consumer
path may sleep, poll a clock, or re-read the store to discover that a bar
closed.

#### Scenario: One item per settled bar, ascending
- **GIVEN** a handler holding a bar series
- **WHEN** `feed` is consumed
- **THEN** it yields exactly one `(frame, stamp)` item per settled bar in
  ascending stamp order, and each yielded `stamp` equals the bar's open stamp

#### Scenario: The frame is the closed slice behind the stamp
- **GIVEN** a feed item with a lookback window
- **WHEN** its frame is compared with the handler's own `get_data` read ending
  at `closed_bar_asof(stamp, cadence)`
- **THEN** the two are equal, so the fed frame is the bars a decision may read
  and never the still-forming bar at the stamp

#### Scenario: An empty frame is delivered, not skipped
- **GIVEN** a feed event that precedes every bar the handler holds
- **WHEN** the item is delivered
- **THEN** it carries an empty frame and its stamp, and the consumer must not
  index into the frame

#### Scenario: A live feed waits without polling
- **GIVEN** a live feed whose stream has not yet banked the next bucket
- **WHEN** the consumer awaits the next item
- **THEN** the item arrives on the stream's settlement notification, with no
  clock read, sleep, or store re-read on the consumer path

### Requirement: Research reads are a pull

A handler MUST offer
`get_data(instrument, kind, cadence, start, end, *, use_cache=True)`, returning
the bars of `[start, end]` for research, simulation, and reporting (the
backtester's loader, the equity curve, the benchmark). The returned frame MUST
carry the canonical bar columns and the canonical naive-UTC index.

#### Scenario: A research window returns the canonical frame
- **GIVEN** a handler for a `bars` read
- **WHEN** `get_data` is called over a window the handler holds
- **THEN** the frame carries the canonical bar columns in canonical order and
  a naive-UTC index, and no bar newer than the last closed one at `end`

#### Scenario: An empty view does not raise
- **GIVEN** a window with no bars inside it
- **WHEN** `get_data` is called
- **THEN** it returns an empty frame rather than raising

### Requirement: Settled-bar rule

A handler MUST serve only fully settled bars. The live handler's in-memory
store MUST append a bucket only when all its minutes have arrived, so a
partially formed bar is never visible to a read and a bar is never served
newer than the stream has closed. A bounded read MUST likewise stop at the
last bar closed as of its end bound. The replay handlers MUST apply the same
closed-bar rule, so a fed frame and a pulled frame can never disagree about
which bars had closed.

#### Scenario: Settled-bar guarantee
- **GIVEN** a live minute stream for a cadence
- **WHEN** a bucket is still accumulating minutes
- **THEN** no read or feed sees that partial bar
- **WHEN** its final minute arrives
- **THEN** the settled bar becomes visible atomically

#### Scenario: A bounded read excludes the open bar
- **GIVEN** an intraday read whose end bound falls inside a bar
- **WHEN** the handler answers
- **THEN** the returned frame stops at the last bar closed by that bound, and a
  daily read likewise excludes the still-forming session bar

### Requirement: Replay is the deterministic twin of live

The replay handlers MUST turn their resident series into decision items with
the same rule the live feed applies: one item per bar, ascending, each frame
ending at the last bar closed as of that bar's open stamp. Because both sides
use one rule, the same served series MUST produce identical items in backtest
and live.

#### Scenario: Live and replayed items agree
- **GIVEN** the same bar series served by a replay handler and banked by a live
  handler's stream
- **WHEN** both feeds are consumed for the same events
- **THEN** the items are identical frame-for-frame and stamp-for-stamp

#### Scenario: Replay waits on nothing
- **GIVEN** a replay handler whose series is already resident
- **WHEN** its feed is consumed
- **THEN** every item is produced without a clock read, a sleep, or a network
  call

### Requirement: Adjusted bars are the decision surface

The `kind` a read names MUST select the adjustment space: `bars` is the
adjusted series decisions run on, and `raw_bars` is the unadjusted series
backtest execution prices from. A decision frame MUST be built from adjusted
bars only; raw closes MUST NOT be readable by the author body on the live
path. A handler that cannot answer a requested kind MUST raise rather than
serving the other space.

#### Scenario: Raw closes stay out of decisions
- **GIVEN** a live decision frame
- **WHEN** the author body reads it
- **THEN** it carries adjusted bars only, with no raw-close column

#### Scenario: Raw bars are a separate kind
- **GIVEN** a handler asked for `raw_bars`
- **WHEN** it answers
- **THEN** the frame is the unadjusted series, distinct from the same range's
  `bars` frame when corporate actions apply

### Requirement: Live fast path and seed/edge semantics

The live handler MUST keep an in-memory store keyed by
`(symbol, cadence, adjustment)` with these invariants: a bucket is appended
only when fully settled, the store is seeded from history before the run, and
the appended tail is served identically for both adjustment keys. A read
covered by the store MUST be answered without disk or network access; a read
outside coverage MUST fall back to cache/REST and log the miss. A pre-open or
startup read MUST be served from the seed or wait for the stream edge — it
MUST NOT fabricate a bar — and the seed boundary MUST extend through the next
decision bar so a warmup never truncates freshly banked bars.

#### Scenario: Fast-path coverage
- **GIVEN** a seeded store covering a read window
- **WHEN** the handler answers that window
- **THEN** it answers from the in-memory store with no disk or network access

#### Scenario: Fast-path miss falls back
- **GIVEN** a read window not covered by the in-memory store
- **WHEN** the handler answers it
- **THEN** it falls back to cache/REST and logs the miss

#### Scenario: Pre-open reads are seeded, never fabricated
- **GIVEN** a pre-open request for a bar the stream has not banked yet
- **WHEN** the handler answers
- **THEN** it serves seeded history or waits for the stream edge rather than
  inventing the bar

#### Scenario: Seed never truncates the decision edge
- **GIVEN** a pre-open seed for a decision cadence
- **WHEN** the first decision bars are banked
- **THEN** the seed reaches through the next decision bar and the stream
  supplies the edge

### Requirement: Persistent cache

The live handler MUST cache fetched history to disk, keyed by provider,
symbol, cadence, and adjustment space, and MUST serve cached windows without
re-fetching when `use_cache` is true. Cache reads MUST be byte-stable with
respect to the fetch one would otherwise perform. Cache writes MUST be
idempotent and convergent; payloads MAY be compressed.

#### Scenario: Second fetch hits cache
- **GIVEN** a window already fetched once
- **WHEN** it is requested again with `use_cache=True`
- **THEN** no network call occurs and the returned frame equals the first fetch

#### Scenario: Adjustments do not collide
- **GIVEN** the same symbol and cadence read as `bars` and as `raw_bars`
- **WHEN** both are fetched and cached
- **THEN** they resolve to different cache entries, and each returns its own
  adjustment space

#### Scenario: Warm re-run writes nothing
- **GIVEN** a window fully cached with data coverage
- **WHEN** the same window is committed again
- **THEN** no new partition file is written, no file is deleted, and the
  catalog tracks the same active files as before

#### Scenario: Partial window grows without duplication
- **GIVEN** a day partition cached for the first half of a session
- **WHEN** the second half is fetched and committed
- **THEN** the cache gains the second half's rows, the superseded generation is
  reclaimed, and no duplicate copy of the first half's rows remains on disk

#### Scenario: Compressed payload reads back identically
- **GIVEN** a partition stored with a compression codec
- **WHEN** a range read covers it
- **THEN** the returned rows equal the rows a decompressed store would return
  byte-for-byte

### Requirement: Cache location resolution

The persistent cache root MUST resolve to one machine-level, user-writable
directory shared by all checkouts of the SDK on a machine: a `QI_CACHE_DIR`
environment variable overrides, then a platform default (`~/.qi/cache/` on
POSIX, `%LOCALAPPDATA%/qi/cache` on Windows), and the default MUST NOT be
inside a repository checkout. A handler-level `cache_dir` argument MUST
override resolution. An absent root MUST degrade to the fetch-on-miss path.

#### Scenario: Checkouts share one cache
- **GIVEN** two checkouts of the SDK on one machine with no `QI_CACHE_DIR`
- **WHEN** the first fetches and caches a window and the second fetches the same
  window with `use_cache=True`
- **THEN** the second resolves to the same disk cache entry, performs no network
  call, and returns identical rows

#### Scenario: Env override wins
- **GIVEN** `QI_CACHE_DIR` set to a directory
- **WHEN** a handler constructs without an explicit `cache_dir`
- **THEN** the cache root is the `QI_CACHE_DIR` directory

#### Scenario: No repo-local default
- **GIVEN** default resolution with no env override
- **WHEN** a handler constructs and caches data
- **THEN** no cache file is created inside the repository checkout

#### Scenario: Explicit root respected
- **GIVEN** a handler constructed with an explicit `cache_dir`
- **WHEN** it caches data
- **THEN** the data lands in the explicit directory regardless of env/default
  resolution

#### Scenario: Missing root self-heals
- **GIVEN** an empty cache root with no cached entries
- **WHEN** a fetch occurs with `use_cache=True`
- **THEN** the data is fetched from the provider, served, and cached for the
  next request

### Requirement: Cache concurrency

A cached catalog MUST support many concurrent readers alongside a writer:
reads MUST be lock-free and observe only fully published data; writes MUST
serialize behind one write lock per catalog and publish atomically.
Reading MUST NOT require any special open mode — every read validates
coverage at call time and a consumer becomes a writer only via a write
method. Constructor side-effects MUST be safe concurrently with a writer
and MUST never remove an in-flight temp file.

#### Scenario: Read during write observes committed data only
- **GIVEN** a writer publishing a new generation of a partition
- **WHEN** a reader concurrently requests a range covering it
- **THEN** the reader returns only the previously committed data or the fully
  published new data — never a partial file or a temp file

#### Scenario: Concurrent writers serialize
- **GIVEN** two threads committing different windows to the same cache object
- **WHEN** both commit without external synchronization
- **THEN** the commits are serialized by the write lock, both complete, and the
  catalog remains consistent and readable afterwards

#### Scenario: Reads need no special open mode
- **GIVEN** a consumer that only calls read and coverage methods on a cache
  object for an absent catalog
- **WHEN** it requests a range
- **THEN** it receives a miss result and no writer side-effects have run

#### Scenario: Cleanup never removes an in-flight temp file
- **GIVEN** a writer has created a tmp file and not yet renamed it
- **WHEN** a temp-file cleanup pass runs concurrently
- **THEN** the in-flight tmp file is left in place and the publish completes

### Requirement: Backtest replay handler

The backtest handler MUST serve the run window by replaying bars it holds, as
both a push feed and a pull read. It MUST load lazily: the first read of a
`(symbol, kind, cadence)` loads that window through its injected loader and
keeps the frame, and later reads are served from that resident frame by index
lookup — no per-bar re-read and no per-bar re-parse. A read that escapes the
resident span MUST widen it to the union of both when a loader exists; a
seeded frame MUST simply answer empty beyond its span. No read or feed MAY
serve bars outside the run window. A handler with neither a resident frame nor
a loader MUST raise — a mis-wired run is a wiring bug, not a valid read of
nothing.

#### Scenario: Fast slice of the resident frame
- **GIVEN** a backtest run over a loaded series
- **WHEN** a window is requested
- **THEN** it is served from the resident frame by index lookup, without
  re-parsing or re-reading the source

#### Scenario: Out-of-span read widens once
- **GIVEN** a resident frame and a loader
- **WHEN** a read reaches past the resident span
- **THEN** the handler loads the union of both spans and serves from the result

#### Scenario: No loader and no frame raises
- **GIVEN** a handler with no resident frame and no loader
- **WHEN** a read is attempted
- **THEN** it raises a readable error naming the read key instead of returning
  an empty frame

#### Scenario: The run window bounds every read
- **GIVEN** a handler constructed with a run window
- **WHEN** a read or feed requests bars outside it
- **THEN** the served bars are clamped to the window

### Requirement: Data-source registration and discovery

Data sources MUST be registerable by name (built-in `alpaca` live handler and
`backtest` replay handler; entry-point group `quant.datasources` for extras)
and resolved from strategy/runtime config, as the sibling of the venue and
strategy registries. Built-ins MUST resolve lazily, so importing `quant.data`
imports neither the broker SDK nor the terminal backtest package. A source MAY
declare the `(venue, symbol, kind, cadence)` read keys it offers, enabling
discovery by capability. An unknown data-source name MUST fail configuration
loudly with the available names listed.

#### Scenario: Data source resolved by name
- **GIVEN** config naming a registered data source
- **WHEN** the runtime resolves it
- **THEN** the corresponding handler is constructed with the configured
  parameters

#### Scenario: External data source via entry point
- **GIVEN** another distribution registers a data source under `quant.datasources`
- **WHEN** that name is resolved
- **THEN** the entry-point handler is returned without SDK code changes

#### Scenario: Unknown data source rejected
- **GIVEN** config naming an unregistered data source
- **WHEN** the runtime resolves it
- **THEN** configuration fails with a message listing registered names

#### Scenario: Custom source discovered by its offers
- **GIVEN** a data source declaring `(venue, symbol, kind, cadence)` offers
- **WHEN** discovery runs for one of those read keys
- **THEN** the source is found by that declared offer

### Requirement: Handler conformance across environments

A handler is only trustworthy for research-to-live parity if it answers the
same bar shape and the same closed-bar rule in both environments: the
canonical column set, naive-UTC index normalization, and the settled-bar
rule. Qi's shipped handlers MUST satisfy this in both environments, and a
custom handler MUST satisfy it to back paper/live runs.

#### Scenario: Live and backtest shapes agree
- **GIVEN** the same `(instrument, "bars", cadence)` read on the live handler
  and on the backtest handler
- **WHEN** both answer
- **THEN** the frames carry the same column names and the same timestamp
  normalization

#### Scenario: A handler bypassing the boundary fails
- **GIVEN** a handler that emits frames without routing through the canonical
  timestamp boundary
- **WHEN** the conformance checks run
- **THEN** they fail loudly rather than silently risking backtest/live drift
