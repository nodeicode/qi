# Spec Delta

## MODIFIED Requirements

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

## ADDED Requirements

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
