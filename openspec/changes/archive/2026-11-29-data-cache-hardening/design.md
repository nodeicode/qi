# Design — data-cache-hardening

## Context

The current primitive is `ArrowIpcCache` in `quant/data/cache/core.py`: a
SQLite catalog (`catalog.sqlite`) indexes per-day Arrow IPC partition files
(`data/<key-hash>/date=YYYY-MM-DD/<hex>.arrow`) plus exact fetch-coverage
segments. The full measured anatomy is in the Appendix; the summary is
that the design fails at 1 GB+ — on a 1-second quote workload the cache is
≈1.9 GB on disk (~900 MB active + ~977 MB stale generations) — in four ways:

```
commit_timeseries  (inside self._lock)                    cost per partition
─────────────────────────────────────────────────────────────────────────────
  per date touched:
    1. read existing active partition back                 I/O (whole file)
    2. merge + normalize (pandas round trip)               3.6 ms  ← dominant
    3. write brand-new uuid4 generation (tmp+fsync+        ~1 ms + fsync
       read-back parse + rename)
    4. sha256 full file                                    0.6 ms
    5. deactivate old row (active=0) — file NEVER unlinked → stale growth
─────────────────────────────────────────────────────────────────────────────
warm re-run re-committing 1,500 partitions: ~8 s write-path CPU, ~2.2 GB
written for a ~1.1 GB active set; +977 MB stale generations on disk
```

Reads parse every intersecting day partition in full to serve one
at-or-before row (per-lookup cost is shape-dependent, not size-dependent).
The cache root defaults to `quant/data/data_cache/` inside the repo, so
every worktree re-downloads the same data. This design fixes the write
path, the location, and the concurrency contract; read-path format changes
are benchmark-gated (D7).

## Goals / Non-Goals

**Goals**

- Warm re-runs write nothing; incremental fetches write only genuinely new
  intervals; on-disk size tracks the active set (GC).
- Disk usage ~4× smaller from compression; payload format stays Arrow IPC
  with an unchanged catalog schema.
- One machine-level cache root shared by all checkouts, env-overridable.
- Safe concurrency by default: many readers + serialized writes, atomic
  publication, no special open mode for readers.
- Deterministic behavior preserved (golden replay, byte-stability).

**Non-Goals**

- No read-only open mode or open-semantics variants (anti-pattern for a
  validate-at-call cache; see D6).
- No read-path page cache, no Parquet payload migration in this change —
  benchmark-gated follow-ups (D7).
- No change to partition row content, column names, timestamp
  normalization, or coverage semantics (`missing_ranges` precision at ns).

## Decisions

### D1 — Cache root resolution: `QI_CACHE_DIR` → platform default

New resolver (one small function in `quant/data/cache/`, e.g.
`resolve_cache_root() -> Path`):

1. `QI_CACHE_DIR` env var if set and non-empty.
2. POSIX: `~/.qi/cache/`; Windows: `%LOCALAPPDATA%/qi/cache`.

`AlpacaDataHandler.__init__` uses it when `cache_dir is None`; the explicit
`cache_dir` parameter stays for tests and hermetic setups. An empty root
self-heals via the existing fetch-on-miss path — no migration tooling.

- *Alternative — XDG_CACHE_HOME:* rejected; Qi is cross-platform and
  `QI_`-prefixed matches the existing `QI_CONFIG_JSON` convention, with one
  documented var instead of platform-specific defaults leaking into code.
- *Alternative — migrate/relocate existing repo-local caches:* rejected;
  fresh start is simpler and self-heals. `QI_CACHE_DIR` pointing at an old
  populated `data_cache` reuses it without re-download — that is the
  migration lever.
- Keys are hashes of canonical JSON including `schema_version`, so two Qi
  versions sharing one root cannot collide; a future catalog layout bumps
  to a new subdir (`arrow_ipc_v2`) rather than migrating in place.

### D2 — Idempotent, outcome-aware commits; immutable day partitions

`commit_timeseries` makes its skip decision from **coverage, not bytes**:
the catalog already records exact fetched ranges (`coverage_segments` with
`outcome IN ('data','empty')`). "Coverage" is deliberately **not open-
ended**: it is the exact-fetch covenant. Every commit receives
`covered_ranges` the caller declares as the provider-fetch ranges that
produced the table (the current callers pass the exact request window,
e.g. `[(req_start, req_end)]` in `stock.py`), and success/failure at fetch
granularity is recorded as `outcome='data'` (rows materialized) vs
`outcome='empty'` (provider returned nothing, nothing to store). There is
no heuristic — no sampling, no cadence inference, no gap guesswork.

**The skip decision, exactly.** For each incoming commit:

1. Normalize the table (sort, dedupe by `identity_columns`), group rows by
   UTC calendar day (unchanged bucketing rule); hash each day's normalized
   content (schema + column buffers).
2. Per day, the day's *claimed interval* is the intersection of the
   caller's `covered_ranges` with that day, i.e. what this fetch claims to
   have materialized for the day. Rows are the evidence; ranges are the
   covenant. Coverage is recorded at commit and used by `missing_ranges` /
   `is_covered` for refetch suppression and retry policy — it is a fetch
   covenant, not a row-content guarantee.
3. Skip the day iff **all** of:
   - the incoming day's content digest equals the active partition's
     stored `content_digest` (written once at publish; a partition whose
     catalog records no digest — legacy rows — never matches and always
     rewrites until re-published),
   - the day's **active partition file exists** on disk, and
   - the active partition's catalog `schema_fingerprint` equals the
     incoming schema's (the digest covers schema too; kept as a cheap gate).
   Content equality is the gate because coverage records that a fetch range
   was fetched successfully, not which rows it returned — a range marked
   `data` may be sparse, so coverage alone could authorize skipping rows a
   partition does not contain. The file-exists check additionally prevents
   a covered-but-missing day from being skipped into a silent-empty read.
   All checks are catalog reads + `os.path.exists` + an O(incoming) hash —
   the active partition is never re-read or re-hashed at skip time.
4. Otherwise the day is written (merge existing active partition rows +
   new rows, dedupe keep=last, one fresh generation, old one GC'd per D3),
   and the caller's `covered_ranges` are recorded as segments (`data` when
   rows were materialized, `empty` when not) in the same transaction.

Only days that actually *grow* (rare — caches fill once) pay a one-day
rewrite; warm re-runs (identical content) pay nothing. Out-of-order
re-commits of a subset window rewrite harmlessly (merge keeps all rows).

When a day's partition file is lost and later rebuilt, only the lost day's
portion of each overlapping coverage segment is withdrawn (preserving
neighbor days covered by the same multi-day fetch segment, with their
freshness); the rebuild's own ranges are re-recorded, so coverage never
claims rows the replacement lacks.

`is_covered` gains outcome awareness (`outcomes=("data", | "empty" | both)`)
so callers choose their retry policy: skip data-covered windows but keep
retrying `empty` days. The herdr-core preload skip is currently
outcome-blind — it would silently stop retrying provider-empty contract-
days; D2 restores that choice to the caller.

**Generalization across data types.** The mechanics are agnostic to what
rows represent: the bucket key is the row timestamp's UTC calendar day, so
any immutable timestamped stream — bars, ticks, trades, quotes, option
tape, derived-market prints — buckets deterministically, byte-stably, and
provider-independently, and a day's rows live in exactly one partition
file. Two regime notes:

- **24-hour / near-24h instruments** (futures Globex, crypto): a UTC
  calendar day is still a deterministic storage chunk; the trading session
  may cross midnight and simply spans two partitions, which
  `read_range` already concatenates. Coverage stays range-based, so the
  fetch covenant is unaffected by which calendar day the rows land in.
- **Very high-frequency streams** (tick-level prints): a busy day's
  partition can grow large, and a sparse lookup would parse the whole
  partition. That is the read-path concern D7 owns (shard or format
  change, benchmark-gated) — day bucketing itself does not cause it, and
  changing the bucket to sessions would leak venue/calendar knowledge into
  the data layer. Day bucketing holds across all types; the read unit is
  the D7 decision.
- **Per-window chunk files** (sub-day files so a growing day rewrites only
  its chunk) stay rejected for boring-first: more files, more index rows,
  multi-file reads, for a case (growing an already-fetched day) that is
  rare in every current workload.
- **Coverage-based skips (any variant: envelope, per-range, outcome-aware)**
  were tried and rejected on evidence: coverage is a fetch covenant, not a
  content guarantee, so it can authorize skipping rows a sparse or partial
  partition lacks (found by adversarial review + a model-based property
  test). The shipped skip tests *content equality* via a stored per-partition
  digest — O(incoming) at skip time, never re-reading the active partition.

### D3 — GC: unlink on supersede, age-aware sweep as catch-all

The supersede path (deactivate old row + insert new generation + insert
coverage, one SQLite transaction) unlinks the old partition file after the
transaction commits, inside the single-writer lock. POSIX semantics make
this safe for concurrent readers of the old file (open fd/mmap stays valid;
new readers follow the catalog to the new file). On platforms where unlink
of an open file fails (`OSError`), the file is left for the maintenance
sweep: an age-aware pass (stale inactive files only) added alongside
`validate()`/`stats()`. Disk converges to the active set; the +977 MB
stale class becomes impossible.

- *Alternative — background async GC thread:* rejected — a silent second
  writer breaks the single-writer model and determinism; sync unlink at
  commit is bounded and visible.

### D4 — Compression: zstd-3 in `_write_table`

`IpcWriteOptions(compression=pa.Codec("zstd", 3))` on the file writer;
per-buffer compression, schema unchanged, `memory_map` reads unchanged.
Measured on the 1s quote shape: 733 KB → 188 KB (3.9×) at 3.7 ms; zstd-19
gains only 13% more at 12× the write time; zstd-3 is the sweat spot.

- *Alternative — zstd-10/19:* rejected by measurement.
- *Alternative — lz4:* faster but weaker; revisit only if a hot small-cache
  workload appears.
- *Alternative — delta/dictionary encoding of quote columns:* better ratio
  on ~76%-repeat series, but changes Arrow column types (non-standard IPC
  types) and the schema fingerprint; deferred as a spec'd future option,
  re-benchmarked after zstd lands.
- Codec is per-file; readers open any codec transparently, so mixed-codec
  catalogs (e.g. during rollout or revert) are fine.

### D5 — Drop read-back validation from the commit hot path

Remove the `memory_map + open_file + read_all` round-trip of the just-written
tmp file from `_write_table`. Crash safety is already guaranteed by the
existing ordering — write tmp → fsync tmp → atomic rename → publish in
catalog: a crash before fsync leaves a tmp that never gets renamed, and the
next construction's cleanup removes it. The read-back was a writer
self-check for encoder/schema bugs at the cost of a full extra parse per
commit; that integrity surface already exists in `validate()` (parses
active files and compares checksums), which keeps a corruption-injection
test (`test_validation_deactivates_corrupted_active_file`). A debug env
toggle (e.g. `QI_CACHE_VERIFY_WRITE=1`) restores the write self-check for
encoder work.

### D6 — Concurrency model: no open semantics, serialize writes, lock-free reads

The design point that replaces any read-only idea:

- **Every consumer is a potential writer.** Reads validate coverage at call
  time on the normal object; a consumer becomes a writer only by calling a
  write method. There is no read-only mode and no per-use open contract —
  the primitive has exactly one way to be opened.
- **Reads are lock-free.** Reads open their own SQLite connection and follow
  the catalog to published files; SQLite WAL gives snapshot-consistent
  reads alongside one writer. Atomic rename is the file publication
  primitive — readers only ever map a fully-published file.
- **Writes serialize behind the instance write lock** (`threading.RLock`,
  already present) — the default single-writer contract per catalog.
- **Prepare outside the lock, publish inside.** Restructure
  `commit_timeseries` into two phases: (1) *prepare*, outside the lock —
  the expensive pandas normalize (measured 3.6 ms of 5.3 ms per partition)
  and any per-day merge/checksum work; (2) *publish*, inside the lock —
  re-check the coverage skip decision, write the tmp + fsync, rename,
  SQLite transaction (deactivate/insert/GC/coverage/coalesce). This shortens
  the writer critical section to renames + one transaction and lets
  concurrent writers overlap their expensive parts. (v1 keeps the merge +
  file write inside the lock and moves only the normalize out; moving the
  full prepare out is a benchmark-gated refinement.)
- **Cross-process:** SQLite WAL + `busy_timeout` (already set) make
  multi-process access safe with one writer; the documented contract is
  one writer process per catalog, unlimited readers.
- **Constructor side-effects are safe to run concurrently:** `mkdir
  exist_ok` and `CREATE ... IF NOT EXISTS` DDL are idempotent. The one
  hazard — `cleanup_temporary_files()` deleting a concurrent writer's
  in-flight tmp — is fixed by making cleanup **age-aware** (only tmps
  older than a stale threshold, e.g. mtime > 1 h): a fresh in-flight tmp
  is never a target.

**Why no read-only mode:** the cache is validate-at-call — a consumer
cannot know whether data is cached or must be fetched (and then cached)
until the call happens, so every consumer is a potential writer. A
read-only open would be a policy lie, add a parallel open path to document
and test, and reintroduce the constructor-side-effect debate it was meant
to solve. Write side-effects already live behind explicit typed methods
(`commit_timeseries`, `put_reference`, `clear`); the only genuinely
primitive-level concerns are the ones addressed here: parallelism safety,
atomicity, and no side-effect races.

### D7 — Read path: benchmark-gated, no speculative additions

Keep IPC as the payload. Add one benchmark/spike task that measures on a
real 1-second cache: (a) warm-run read profile — distinct partitions
touched × parse counts × time; (b) IPC-zstd vs Parquet-zstd for sparse
1-row lookups in 23.4k-row partitions. Decision rule: adopt a parsed-table
page cache only if repeated parses dominate the measured profile; adopt
Parquet only if it cuts measured read time ≥10× on the profile. Nothing in
D1–D6 precludes either later — both are additive (page cache) or storage
swaps behind `_write_table`/`_read_file` with the catalog untouched.

## Risks / Trade-offs

- [Windows cannot unlink a file open by a reader/mmap] → unlink inside the
  lock, `OSError` tolerated; the details go to the maintenance sweep.
- [Compression makes golden regression tests compare compressed bytes]
  → golden tests compare logical rows, and IPC compression is deterministic
  for identical input + codec; schema fingerprint (catalog) is codec-free.
- [Shared root across projects/versions collides] → keys are canonical-JSON
  hashes incl. `schema_version`; future layout bumps use a new subdir.
- [Switching the default root strands populated repo-local caches]
  → QI_CACHE_DIR can point at the old populated directory; otherwise the
  empty root self-heals via fetch-on-miss.
- [Prepare-outside-lock makes a second process publish a stale merge]
  → the coverage-skip decision is re-checked inside the lock before
  publication; v1 keeps the merge+write inside the lock (only normalize
  moves out) to stay obviously correct.
- [Cleanup age threshold deletes a legitimately long writer tmp] → the
  threshold is far above any observed write duration; a writer never pauses
  longer than the threshold mid-rename.

## Migration Plan

Deploy order (each step independently revertible):

1. **Location** — resolver + `QI_CACHE_DIR`; default flips to the
   machine-level root. Revert: none needed beyond env var; per-checkout
   `cache_dir=` still works; old repo caches remain gitignored.
2. **Write-path convergence** — outcome-aware coverage, idempotent
   commits, GC on supersede. Revert: catalog semantics unchanged; a full
   `clear()` rebuild restores any prior state.
3. **Compression** — zstd-3 on new writes; old uncompressed files keep
   reading (codec per file). Revert: stop writing compressed; reads remain
   valid across both.
4. **Concurrency** — normalize-outside-lock restructure + age-aware tmp
   cleanup. Revert: safe to revert to the previous locked shape; API and
   behavior (excluding races) identical.
5. **Benchmark spike** — read-profile results land in the Appendix's
   Benchmark record and drive any follow-up change.

Doc sync is part of this change's tasks: `agents/data-access.md`
(location invariant + where-it-lives) and `docs/quickstart.md` +
`docs/deployment.md` (one line each). The research notes that preceded
this change are folded into the Appendix and no longer exist as a
standalone doc.

## Open Questions

- Exact name of the debug verification toggle (`QI_CACHE_VERIFY_WRITE` vs a
  constructor flag) — deferrable to implementation; does not change specs,
  approach, or task shape.
- Whether the maintenance sweep (stale inactive files, age-aware tmp
  cleanup) runs inline in `validate()` or as a standalone call — task-level
  detail.

## Appendix — measured evidence

All numbers below were measured on this machine (macOS arm64, Python 3.12,
pyarrow 21.0.0) against partitions shaped like real CBBO-1s contract-days:
`timestamp` (naive-UTC ns) + `bid`/`ask`/`mid` float64, 23,400 rows per
6.5-hour session (1 snapshot/second). They exist to size the failure and
validate the D1–D7 choices; benchmark tasks 5.1–5.3 append their results
under Benchmark record.

### Workload anatomy

A real split of the cache the primitive must serve:

| era | contracts | rows/contract | bytes/contract | subtotal |
|---|---|---|---|---|
| 1-minute bars (2022 → 2025-02) | 2,792 | ~390 | ~14 KB | 39 MB |
| 1-second quotes (2025-02 →) | 1,497 | ~18,800 | ~590 KB | 860 MB |
| active files | 4,289 | | | ~900 MB |
| stale `active=0` generations | | | | +977 MB |
| total on disk | | | | ≈1.9 GB |

Two facts dominate every read- and write-path decision:

- **One second-level contract-day is a tape, not "a few numbers"**: a full
  6.5-hour session at 1 snapshot/second is 23,400 rows; 4 float64 columns
  is ~0.7 MB uncompressed. 1-second granularity is 60× denser than
  1-minute (23,400 vs 390 rows per session).
- **Reads are single-row lookups at-or-before a fill instant** with a
  native max-age cap (1s for the 1s schema, 60s for the 1m schema): a
  fill needs rows within `[T-1s, T]` — one or two rows out of 23,400 —
  while the reader materializes the entire day partition, four legs per
  fill, every fill.

### Commit-path cost model

One commit of one 23,400-row × 4-column partition (733 KB plain IPC):

| step | cost |
|---|---|
| IPC write (uncompressed) | 0.9 ms |
| fsync | 0.03 ms |
| full-file sha256 checksum | 0.6 ms (~2.1 GB/s; 1 GB ≈ 0.5 s) |
| mmap + `read_all` read-back validation | 0.2 ms |
| pandas normalize (to_pandas + sort + dedupe + from_pandas) | 3.6 ms |
| **one commit of one partition** | **≈5.3 ms** |

The pandas round-trip is the largest single line item — any fix must stop
routing every write through a full normalize of the *merged* history, not
just compress the payload. Scaling to today's shape — a warm re-run that
re-commits ~1,500 partitions because nothing is idempotent:

- ~8 s of write-path CPU before any I/O contention;
- ~2.2 GB written to serve a ~1.1 GB active set (1,500 new generations +
  their fsync-hashed orphans).

### Codec measurements

| codec | bytes | ratio | write time |
|---|---|---|---|
| none | 733 KB | 1.0× | 0.9 ms |
| zstd-3 | 188 KB | 3.9× | 3.7 ms |
| zstd-10 | 175 KB | 4.2× | 8.5 ms |
| zstd-19 | 163 KB | 4.5× | 46 ms |

zstd-3 is the sweat spot (~4× at negligible cost); zstd-19 gains 13% at
12× the write time. Real quote series are more repeat-heavy than the
synthetic (~76% identical consecutive values), so delta/dictionary encoding
would beat zstd further, but it would change Arrow column types (D4). A
zstd-3 IPC file memory-maps and reads back identically (round-trip
verified; ~1.5 ms for one partition). LZ4 trades ratio for speed and
remains an option for smaller, hotter caches; gzip/brotli offer no point
over zstd here.

### Verdict on the failure's origin

Both failures are **defects of the shared primitive** (`cache/core.py` on
Qi main), not of any single caller: `commit_timeseries` has always
rewritten the full partition as a fresh `uuid4` generation, flipped the
old row to `active=0` without unlinking, written uncompressed, and re-
committed identical windows on every warm run. Caller code amplified it
(the herdr-core pipeline fetched whole sessions at 1-second granularity
and re-committed every leg per run; `data_handler.py` issues `put` +
`update_coverage` per fetch), but the fixes belong in the primitive where
every worktree inherits them.

### Benchmark record

Measured on this machine (macOS arm64, pyarrow 21) with a synthetic 1-second
quote cache of 15 contract-like keys × 23,400-row (1s) partitions, 3 warm-run
rounds (the ad-hoc measurement script used is not shipped).

**Read profile (5.1).** 183 reads parsed 15 distinct partitions — ≈12 parses per
partition in one warm run — to serve mostly 1-row at-or-before lookups:

| metric | value |
|---|---|
| distinct partitions touched | 15 |
| reads / partition parses | 183 |
| parse volume | 501 MB (for ~183 mostly-1-row reads) |
| wall time (183 reads) | 1.48 s |
| per-read throughput | ~123 reads/s |
| avg partition (zstd-3) | 187 KB |

**Sparse-lookup payload comparison (5.2).** One 1-row as-of in a 23,400-row
partition, per-lookup wall time:

| codec/format | per-lookup |
|---|---|
| IPC-zstd (whole-file parse) | 1.12 ms |
| Parquet-zstd (row-group + column pruning) | 26.8 ms |

**Decision (5.3).** Parquet is ~24× *slower* here, not faster (and was ~60× on
an earlier run) — the row-group + footer metadata cost dominates at the
read-granularity this workload uses. The ≥10× acceptance rule is not met, so
**IPC-zstd is adopted; no Parquet migration**. The profile instead shows the real read-path lever is the
repeated-parse pattern (each partition parsed ~12× per warm run to serve
1-row lookups) — that argues for a **parsed-table read cache** (page cache),
which remains the benchmark-gated follow-up described in D7, outside this
change. Nothing in D1–D6 precludes it; it is additive behind `_read_file`.
