# Data Access Specification

## Purpose

The data layer both environments share: concrete handlers that each answer one
plain read, `get_data(instrument, kind, cadence, start, end)`. There is no
shared protocol class, no declared subscription and no venue data surface — a
strategy holds the handlers it reads as its own attributes and calls that read
directly. One live handler (REST + persistent cache + in-memory store fed by a
stream) and one backtest replay handler serve the **same canonical bar frame**
for the same series and range, so decisions read identical-shaped bars in
research and production.

`kind` names *which series* a read wants (`bars` is the adjusted series,
`raw_bars` the unadjusted one); it never selects a different column layout.
Each handler publishes the series it can answer in a `kinds` tuple and rejects
a read outside it.

## Requirements

### Requirement: A read names its series at the call site

Every handler MUST expose one read, `get_data(instrument, kind, cadence, start,
end, *, use_cache=True) -> DataFrame`, and a `kinds` tuple naming the series it
answers. The read MUST address a concrete instrument (symbol + venue), a
`kind`, a cadence string, and an inclusive `[start, end]` window — there is no
protocol class, no `Subscription` value, no `Datatype` enum and no declared
subscription set anywhere on this surface. A read whose `kind` is not in the
handler's `kinds` MUST raise a `ValueError` naming the served kinds instead of
returning an empty frame. The shipped `kinds` are `("bars", "raw_bars")` for
the live handler and `("bars",)` for the backtest replay and synthetic
handlers.

#### Scenario: A read carries everything the handler needs
- **GIVEN** a handler and an instrument
- **WHEN** a caller reads it via `get_data(instrument, "bars", "1h", start, end)`
- **THEN** the call resolves with only those arguments — no subscription object
  is constructed and no series is declared beforehand

#### Scenario: An unserved kind fails loudly
- **GIVEN** a handler whose `kinds` is `("bars",)`
- **WHEN** a caller reads `kind="raw_bars"`
- **THEN** the call raises a `ValueError` naming the kinds the handler serves,
  and no empty frame is returned

#### Scenario: One object can serve several series
- **GIVEN** a live handler whose `kinds` is `("bars", "raw_bars")`
- **WHEN** a caller reads the adjusted and then the unadjusted series
- **THEN** both reads succeed, differ only in the adjustment space, and share
  the canonical bar shape

### Requirement: Canonical bar frame

Every handler MUST return frames carrying the canonical bar columns
`BARS_COLUMNS` (`Open`, `High`, `Low`, `Close`, `Volume`) first, in that order,
keeping any additional column the source publishes after them, with a tz-naive
UTC index. `validate_bars(frame)` MUST be the one enforcement point: it raises
`KeyError` when a canonical column is missing, preserves extra columns, and
returns an already-canonical frame unchanged so the read on the decision hot
path is never a copy. A handler serving a series outside the bar shape (a
quote feed, an open-interest series) validates its own frame locally.

#### Scenario: Live and backtest frames agree
- **GIVEN** the same instrument, kind, cadence and range
- **WHEN** it is read from the live handler and from the backtest replay handler
- **THEN** both frames carry the same column names in the same order and the
  same tz-naive UTC index normalization

#### Scenario: A missing canonical column is refused
- **GIVEN** a frame without a `Close` column
- **WHEN** `validate_bars` validates it
- **THEN** it raises a `KeyError` naming the missing columns

#### Scenario: Extra columns ride along
- **GIVEN** a frame carrying the canonical columns plus a `Raw_Close` column
- **WHEN** `validate_bars` validates it
- **THEN** the canonical columns come first, `Raw_Close` is kept after them and
  is never dropped

### Requirement: Only closed bars are served

A read MUST never return a bar that has not finished forming at its `end`
instant. The live path appends a bucket to the in-memory store only when all of
its minutes have arrived (finalize on the last minute), so a partially formed
bar is never visible to a read, and a read never sees a bar newer than the
stream has closed. The backtest replay handler applies the same rule: an
intraday window is trimmed to the last bar that closed at or before `end`, and a
daily window drops the still-forming session bar. The closed-bar computation
MUST be the shared `closed_bar_asof(end_dt, cadence)` rule so both environments
trim identically.

#### Scenario: A forming bar is invisible
- **GIVEN** a live stream whose current bucket is still accumulating minutes
- **WHEN** a read covers that bucket's stamp
- **THEN** the bar is not returned; when its final minute arrives the settled
  bar becomes visible atomically

#### Scenario: Backtest trims the forming bar at the cutoff
- **GIVEN** a backtest read whose `end` falls inside the last bar of the frame
- **WHEN** the window is served
- **THEN** that bar is excluded, so the served window ends on the last closed
  bar — the same shape the live path serves at the same instant

#### Scenario: A gap is never fabricated
- **GIVEN** a live stream that missed minutes of a bucket
- **WHEN** the bucket would settle
- **THEN** the incomplete bucket is dropped rather than published as a bar, and
  a read falls back to history/cache for that span

### Requirement: Live streaming into the in-memory store

The live handler MUST keep an in-memory store keyed by
`(symbol, cadence, adjustment)` in which settled buckets accumulate, and serve
reads from it when covered. It MUST seed that store from history for a warm
lookback and append the live stream's settled buckets, so the stored tail is the
authoritative recent series and a covered read touches neither disk nor network.
A read whose window is not covered MUST fall back to cache/REST and log the miss
rather than returning partial data.

Provisioning MUST be lazy and per read: a read whose cadence the handler can
stream starts the stream for that symbol/interval once, an unchanged
`(symbols, interval)` pair is a no-op so several strategies reading the same
series share one stream, and a failed start leaves the cache/REST path
authoritative. Shutdown MUST stop ingestion idempotently and leave reads falling
back to cache/REST.

#### Scenario: Settled buckets serve covered reads from memory
- **GIVEN** a warmed in-memory store covering a strategy's decision window
- **WHEN** that window is read
- **THEN** the handler answers from the store with no disk or network access

#### Scenario: An uncovered window falls back
- **GIVEN** a read whose window is not covered by the in-memory store
- **WHEN** the handler answers it
- **THEN** it falls back to cache/REST and logs the miss, and no partially
  covered window is presented as complete

#### Scenario: Readers of one series share one stream
- **GIVEN** two strategies reading the same symbol at the same streamable cadence
- **WHEN** each performs its first read
- **THEN** the handler starts exactly one stream for that symbol/interval and
  both reads are served from the same store keys

#### Scenario: Stop is idempotent
- **GIVEN** a handler with an active stream
- **WHEN** `stop_streams()` is called twice, or once with no active stream
- **THEN** both calls return without error and reads continue to resolve from
  cache/REST

### Requirement: Backtest replay is the deterministic twin

The backtest replay handler (`quant/backtest/backtest_data_handler.py`) MUST
serve reads from a resident frame per `(symbol, kind, cadence)` and load it
lazily from an injected loader on the first read of that key, so nothing is
declared up front and no provider read or parse happens per bar. Every later
read MUST be served from the resident frame by index lookup; a read outside the
loaded span MUST widen it to the union of what it holds and what was requested
before serving. A caller that already holds a frame MUST be able to pin it
(`seed`) so a key needs no loader. A read with neither a loader nor a resident
frame MUST raise rather than serve nothing, and no read may be served outside
the run's window.

#### Scenario: First read loads, later reads slice
- **GIVEN** a replay handler with a loader and no resident frame
- **WHEN** the same key is read twice
- **THEN** the loader is called once, and the second read is served from the
  resident frame without touching the loader

#### Scenario: A window past the loaded span widens it
- **GIVEN** a resident frame covering a lookback window
- **WHEN** a later read asks for a window past its end
- **THEN** the handler asks the loader for the union of both spans and serves
  the wider resident frame

#### Scenario: A seeded frame needs no loader
- **GIVEN** a handler given a frame through `seed(...)` for a key
- **WHEN** that key is read
- **THEN** the read is served from the seeded frame without a loader

#### Scenario: A mis-wired replay read fails loudly
- **GIVEN** a handler with no loader and no resident frame for the requested key
- **WHEN** that key is read
- **THEN** the read raises rather than returning an empty frame

### Requirement: Persistent cache

The live handler MUST cache fetched history to disk and serve a cached window
without re-fetching when `use_cache=True`, and the cached frame MUST equal the
frame the fetch would have returned. Cache entries MUST be keyed by the series
identity they were fetched for (provider, symbol, interval, adjustment), so a
cache populated by one provider or adjustment space can never satisfy a read for
another. Cache writes MUST be idempotent and convergent; payloads MAY be
compressed.

#### Scenario: Second fetch hits the cache
- **GIVEN** a span already fetched once
- **WHEN** it is read again with `use_cache=True`
- **THEN** no network call occurs and the returned frame equals the first fetch

#### Scenario: Cache key separates series identity
- **GIVEN** a cached adjusted span for a symbol
- **WHEN** the unadjusted series for that symbol and interval is read
- **THEN** the read resolves to a different cache entry, or a fetch, and never
  to the adjusted data

#### Scenario: Warm re-run writes nothing
- **GIVEN** a span fully cached with `data` coverage
- **WHEN** the same span is committed again
- **THEN** no new partition file is written and no file is deleted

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
POSIX, `%LOCALAPPDATA%/qi/cache` on Windows), and the default MUST NOT be inside
a repository checkout. A handler-level `cache_dir` argument MUST override
resolution. An absent root MUST degrade to the fetch-on-miss path.

#### Scenario: Checkouts share one cache
- **GIVEN** two checkouts of the SDK on one machine with no `QI_CACHE_DIR`
- **WHEN** the first fetches and caches a span and the second reads the same
  span with `use_cache=True`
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

### Requirement: Cache concurrency

A cached catalog MUST support many concurrent readers alongside a writer: reads
MUST be lock-free and observe only fully published data; writes MUST serialize
behind one write lock per catalog and publish atomically. Reading MUST NOT
require any special open mode — every read validates coverage at call time and a
consumer becomes a writer only via a write method. Constructor side-effects MUST
be safe concurrently with a writer and MUST never remove an in-flight temp file.

#### Scenario: Read during write observes committed data only
- **GIVEN** a writer publishing a new generation of a partition
- **WHEN** a reader concurrently requests a range covering it
- **THEN** the reader returns only the previously committed data or the fully
  published new data — never a partial file or a temp file

#### Scenario: Concurrent writers serialize
- **GIVEN** two threads committing different spans to the same cache object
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

### Requirement: Handler registration and discovery

Handlers MUST be registerable by name and resolvable on demand, as the sibling
of the venue and strategy registries: built-ins `alpaca` (live) and `backtest`
(replay) resolve lazily, so importing `quant.data` never imports the live
handler's provider stack nor the terminal `quant.backtest` package, and any
extra distribution registers under the `quant.datasources` entry-point group. An
unknown name MUST raise a `ValueError` listing the available names. A handler
MAY declare the `(venue, symbol, kind, cadence)` read keys it can fulfil so
capability discovery (`find_sources`) can report which registered handlers
answer a given read; a handler declaring no offers stays resolvable by name.

#### Scenario: Handler resolved by name
- **GIVEN** a registered handler name
- **WHEN** `get_datasource(name)` is called
- **THEN** the handler is constructed with the passed parameters

#### Scenario: Built-ins stay lazy
- **GIVEN** a process that imports `quant.data`
- **WHEN** no handler has been requested by name
- **THEN** neither the live provider stack nor the backtest package is imported

#### Scenario: External handler via entry point
- **GIVEN** another distribution registers a handler under `quant.datasources`
- **WHEN** `get_datasource("<that-name>")` is called
- **THEN** the entry-point handler is returned without SDK code changes

#### Scenario: Unknown handler rejected
- **GIVEN** a name that is not registered
- **WHEN** the runtime resolves it
- **THEN** resolution raises a `ValueError` listing the available names

#### Scenario: Discovery by declared read keys
- **GIVEN** a handler registered with offers covering a `(venue, symbol, kind,
  cadence)` read
- **WHEN** `find_sources` is asked for that read
- **THEN** the handler's registered name is returned

### Requirement: Ownership of reads is the strategy's

A strategy that reads data MUST own the handlers it reads as its own attributes
and call `get_data` on them from its `fetch`; the base class holds no data slot,
accepts no data keyword, and the venue serves no data. Handlers MUST arrive at
construction: a strategy takes them as constructor keywords, and a strategy a
generic host must build registers a `build=` instruction that receives the
host's environment and returns a constructed instance. A host MUST NOT attach a
handler to an instance after construction. A strategy that reads but was built
without a handler MUST raise its own clear error naming what it reads and how
it must be constructed.

#### Scenario: One strategy holds several handlers
- **GIVEN** a strategy that reads bars from one handler and quotes from another
- **WHEN** it is constructed with both handlers
- **THEN** both are ordinary attributes of that strategy and each read names its
  own series at the call site

#### Scenario: A host supplies handlers at construction
- **GIVEN** a host that built the handlers a strategy reads
- **WHEN** the host composes that strategy through its registered builder
- **THEN** the strategy holds each handler on its own attribute from
  construction on and reads them from `fetch`

#### Scenario: A strategy with no builder is constructed bare
- **GIVEN** a strategy registered without a `build=` instruction
- **WHEN** a host prepares the run
- **THEN** it constructs the strategy with no arguments and does not attach
  anything

#### Scenario: A missing handler fails loudly
- **GIVEN** a strategy whose `fetch` reads a series and which was constructed
  without one
- **WHEN** `fetch` starts
- **THEN** it raises an error naming the series it reads and how the strategy
  must be constructed, rather than reading nothing

### Requirement: Offline handler for keyless runs

A deterministic offline handler MUST ship so research, tests and examples run
with no network and no credentials: `SyntheticDataHandler` serves a fixed
synthetic business-day bar frame over `[start, end]` for `kind="bars"`, in the
canonical shape with tz-naive UTC bounds, and rejects any other kind. The same
handler MUST be usable directly (as a strategy's own handler) and as the loader
behind the backtest replay handler, so the offline path exercises the shipped
read signature.

#### Scenario: Keyless bars over a window
- **GIVEN** `SyntheticDataHandler()`
- **WHEN** the `bars` series is read over a window
- **THEN** the canonical columns are returned for exactly that window, with no
  network call and no credentials

#### Scenario: Unserved kind rejected
- **GIVEN** `SyntheticDataHandler()`
- **WHEN** `raw_bars` is read
- **THEN** the call raises a `ValueError` naming the served kinds
