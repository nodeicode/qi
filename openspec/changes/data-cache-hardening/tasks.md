# Tasks

Test suite scope: `uv run test -m data` (one suite via
`quant/tests/_runner.py`; `-k` passes through to pytest); lint `uv run
ruff check .`; type `uv run ty check`. Every group lands its own tests and
docs; existing behavior stays byte-stable (golden/determinism tests in
`quant/tests/backtest/` must keep passing after each group).

## 1. System-level cache root

- [x] 1.1 Add `resolve_cache_root()` to the data cache package (new
      `quant/src/quant/data/cache/paths.py`): return `$QI_CACHE_DIR` when
      set and non-empty, else `~/.qi/cache/` (POSIX) or
      `%LOCALAPPDATA%/qi/cache` (Windows); verify with a unit test that
      monkeypatches the env var and home dir and asserts the three branches
      (`quant/tests/data/test_cache_paths.py`).
- [x] 1.2 Wire the resolver into `AlpacaDataHandler.__init__`
      (`quant/src/quant/data/data_handler.py` lines 86-93): only use it
      when `cache_dir is None`; keep the explicit parameter unchanged;
      verify `quant/tests/data/test_data_handler.py` and
      `test_handler_conformance.py` still pass.
- [x] 1.3 Replace the `# Default to quant/data/data_cache` comment with the
      self-contained location rule (env override → platform default →
      explicit override) and assert no cache file is ever created inside
      the repository checkout when the default path resolves; verify via a
      test that constructs a handler with env unset and asserts no
      `data_cache` directory appears under the repo tree.
- [x] 1.4 Document the location surface in `agents/data-access.md` (extend
      invariant 5 and the "where it lives" table) and add one sentence
      each to `docs/quickstart.md` and `docs/deployment.md` (default root,
      `QI_CACHE_DIR` override, self-healing on an empty root); verify all
      doc-internal links resolve and the quickstart commands still run as
      written.

## 2. Write-path convergence (idempotency, GC, integrity)

- [x] 2.1 Add outcome awareness to coverage queries in
      `quant/src/quant/data/cache/core.py`: `is_covered`/`missing_ranges`
      accept an outcome filter (`'data'`, `'empty'`, or both) that pins
      which `coverage_segments` rows count, defaulting to both so existing
      callers are unchanged; verify with tests distinguishing a data-covered
      window from an empty-covered one
      (`quant/tests/data/test_arrow_ipc_cache.py`).
- [x] 2.2 Make `commit_timeseries` skip rewrite for already-covered dates:
      per date group, skip only when the claimed interval is `data`-covered
      (non-expired `fresh_until`, outcome filter), the active partition
      file exists on disk, and its catalog schema fingerprint matches the
      incoming schema — all three checks are catalog reads + file-exists,
      no partition bytes read; verify a new
      `test_recommit_covered_window_writes_nothing` asserts the catalog
      row count and on-disk file set are identical after a second commit
      of the same window, and a second test
      (`test_covered_but_missing_partition_rewrites`) asserts a day whose
      partition file was deleted still rewrites on commit instead of
      skipping into a silent-empty read.
- [x] 2.3 Grow-partial-day correctness: commit a first half of a session,
      then commit the second half, and assert the read returns both halves
      with no duplicated rows and no duplicate copy of the first half on
      disk (superseded generation removed); verify via a new test and the
      existing `test_later_generation_replaces_partition_and_deduplicates`.
- [x] 2.4 GC superseded generations: after the catalog transaction commits a
      replacement row, unlink the old partition file within the write lock,
      tolerating `OSError` (Windows) so the maintenance sweep catches
      stragglers; add an age-aware stale-file sweep alongside
      `validate()`/`stats()`; verify a test asserts the old file is gone
      from disk after the commit and `validate()` still deactivates
      corrupted files (`test_validation_deactivates_corrupted_active_file`).
- [x] 2.5 Remove the read-back validation from `_write_table`
      (`quant/src/quant/data/cache/core.py`: the
      `pa.memory_map(...).read_all()` block after fsync), keeping fsync +
      atomic rename; add a `QI_CACHE_VERIFY_WRITE=1` debug toggle that
      restores it; verify `test_roundtrip_and_exact_coverage` passes and a
      new test confirms a commit still publishes correctly with the toggle
      off while `validate()` catches injected corruption.

## 3. Compression

- [x] 3.1 Write compressed partitions in `_write_table` via
      `ipc.IpcWriteOptions(compression=pa.Codec("zstd", 3))`; verify a new
      test writes a 23,400-row quote-shaped table and asserts the file is
      at least 3× smaller than uncompressed and the read-back rows are
      byte-identical (schema fingerprint in the catalog unchanged).
- [x] 3.2 Mixed-codec compatibility: commit one key uncompressed and
      another compressed, then assert both read_range results are equal to
      their originals and `stats()` counts both; verify the full data test
      scope is green (`uv run test -m data`).

## 4. Concurrency and publication

- [ ] 4.1 Restructure `commit_timeseries` into prepare/publish: move the
      pandas normalize (and per-day frame preparation) outside
      `self._lock`, and re-check the coverage-skip decision inside the lock
      before writing; keep the merge + file write inside the lock for v1;
      verify the two-process golden replay tests
      (`quant/tests/backtest/test_determinism_two_process.py`,
      `test_golden_regression.py`) and
      `test_later_generation_replaces_partition_and_deduplicates` still
      pass.
- [ ] 4.2 Make `cleanup_temporary_files()` age-aware: only delete tmps
      whose mtime is older than a stale threshold (default 1 hour), so an
      in-flight writer's fresh tmp is never removed; verify a test creates a
      fresh tmp and an old tmp, runs cleanup, and asserts only the old one
      is removed.
- [ ] 4.3 Prove concurrent read/write safety: a test where one thread
      publishes new generations while several reader threads read ranges
      covering and straddling the writes; assert readers only ever receive
      committed rows (never partial data or tmp contents) and the catalog
      stays consistent; existing WAL and `busy_timeout` settings unchanged.

## 5. Benchmark spike — read path decisions

- [ ] 5.1 Add a read-profile benchmark (under `quant/tests/data/bench/` or
      `scripts/`): opens a populated 1-second-style cache, replays a warm
      run's read pattern (whole-day range reads, sparse 1-row lookups), and
      reports distinct partitions touched, parses per partition, total
      parse volume, and wall time; run it and record the numbers under
      the Benchmark record in `design.md` (Appendix, `openspec/changes/
      data-cache-hardening/design.md`).
- [ ] 5.2 Add a sparse-lookup payload comparison: for a 23,400-row
      partition, measure bytes read + wall time for (a) IPC-zstd whole-file
      parse and (b) Parquet-zstd with row-group + column pruning, one or a
      hundred lookups; record results; if Parquet cuts measured read time
      ≥10× on the 5.1 profile, note it as the candidate for a follow-up
      change — otherwise record IPC-zstd as sufficient.
- [ ] 5.3 Update the design's Benchmark record with the benchmark outcome
      (page-cache/Parquet accept/reject decision and the evidence) and
      verify it stays consistent with the migration plan.

## Workflow follow-up

- Archive the change after review; verify the `data-access` main spec
  received the delta requirements (location resolution, concurrency, and
  the modified persistent-cache block) after sync.
- Confirm the doc updates the groups' tasks call for (`agents/data-access.md`,
  `docs/quickstart.md`, `docs/deployment.md`) are merged.
