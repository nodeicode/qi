# Proposal

## Why

The shared data cache primitive (`quant/data/cache/core.py`, `ArrowIpcCache`)
does not hold up at the sizes the SDK now hits. Every commit rewrites the
entire affected day partition as a brand-new uncompressed generation, never
reclaims the superseded files, and re-commits identical data on every warm
run. On the CBBO-1s workload this produced ~900 MB active + ~977 MB stale
(≈1.9 GB on disk) and slow warm runs. Independently, the cache is rooted
inside the repo (`quant/data/data_cache/`), so every worktree and clone
re-downloads and re-materializes the same market data from scratch. Both
failures are defects of the primitive, not of any single caller; this
change owns both fixes and their evidence.

## What Changes

- **BREAKING — default cache location.** Default cache root moves from the
  repo-local `quant/data/data_cache/` to one machine-level, user-writable
  root (`~/.qi/cache/` on POSIX, `%LOCALAPPDATA%/qi/cache` on Windows),
  resolved through a single documented surface: `QI_CACHE_DIR` env override,
  then platform default. `AlpacaDataHandler(cache_dir=...)` stays as an
  explicit override (tests and unusual setups keep the knob). All worktrees
  and clones on one machine share one populated cache; an empty new root
  self-heals through the existing fetch-on-miss path.
- **Idempotent, outcome-aware commits.** `commit_timeseries` skips the
  rewrite when the target window already has `data` coverage, and re-commits
  only genuinely missing rows/days: committed day partitions are immutable,
  so warm runs write nothing and incremental fetches write only the new
  intervals. `is_covered` gains outcome awareness (`data` vs `empty`) so a
  skip never silently stops retrying a provider-empty day.
- **GC of superseded generations.** The per-date supersede path unlinks the
  old generation file in the same commit (single-writer), and a maintenance
  sweep removes stale inactive files as a catch-all, so disk converges to
  the active set instead of doubling per rewrite.
- **Compression.** Partition payloads compress with zstd-3 via
  `IpcWriteOptions` (~4× measured on 1-second quote rows; schema unchanged;
  `memory_map` reads unaffected).
- **Write-path hygiene.** Full read-back validation is removed from the
  commit hot path — fsync + atomic rename already guarantee crash safety;
  integrity checking stays in `validate()`, and a debug env toggle restores
  the write self-check.
- **Concurrency model (replaces any read-only semantics).** No read-only
  mode: every consumer validates at call time and may become a writer by
  calling a write method. Reads are lock-free; all writes serialize behind
  the instance write lock by default; the CPU-heavy prepare step (normalize,
  merge, checksum, tmp write) moves **outside** the lock so only publication
  (rename, catalog transaction, GC) holds it. Cross-process safety rests on
  SQLite WAL + busy timeout; constructor temp-file cleanup becomes
  age-aware and leaves the hot path so it cannot race an in-flight rename.
- **Benchmark-gated read-path decisions.** A benchmark task profiles a warm
  run's reads on a real 1-second cache (parse volume profile) and measures
  IPC-zstd vs Parquet sparse lookups. Any read-path page cache or payload
  format change is gated on those numbers; nothing speculative ships now.

## Capabilities

### New Capabilities

None — the cache is part of the data layer, not a new durable behavior
boundary.

### Modified Capabilities

- `data-access`: the persistent-cache requirements change. The location,
  write-convergence (idempotency + GC + compression), and concurrency
  contract are behavior the data layer guarantees, so the capability gains
  a delta spec: a new "cache location resolution" requirement, an extended
  "persistent cache" requirement covering write convergence, and a new
  concurrency requirement (single write-lock default, lock-free reads,
  validate-at-call, no read-only mode).

## Impact

- **Code:** `quant/data/data_handler.py` (default `cache_dir` resolution),
  `quant/data/cache/core.py` (`commit_timeseries`, `_write_table`,
  cleanup, concurrency), new cache-root resolver in `quant/data/cache/`,
  `quant/tests/data/test_arrow_ipc_cache.py`,
  `quant/tests/data/test_data_handler.py`, data conformance tests.
- **Docs:** `agents/data-access.md` (location invariant + where-it-lives),
  `docs/quickstart.md` and `docs/deployment.md` (one line each: default
  location, override, self-healing). The measured evidence that preceded
  this change is folded into this change's `design.md` Appendix — no
  standalone research doc remains.
- **No** new primitives; **no** catalog/schema break (the Arrow IPC catalog
  layout and payload column shape are unchanged; codecs are per-file and
  metadata already records the schema fingerprint).
