"""A small, transactional Arrow IPC cache for immutable historical data.

Arrow IPC is the payload format.  SQLite only indexes files and exact fetched
coverage; market-data rows are never stored in the database.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sqlite3
import threading
import time
import uuid
from collections.abc import Iterable
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, NamedTuple, overload

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc

from .._times import from_ns
from .models import CacheKey, CacheRead, DatasetSpec

# Coverage outcomes recorded per fetched range (see coverage_segments).
_OUTCOMES: tuple[str, ...] = ("data", "empty")
# One UTC calendar day in nanoseconds, the per-day partition granule.
_NS_PER_DAY: int = 86_400_000_000_000
# Bounded resync attempts on a lock-free read that races a supersede unlink.
_RACE_RESYNC_ATTEMPTS: int = 3
# Inactive / tmp files older than this many seconds are reclaimable by sweep.
_INACTIVE_RECLAIM_AGE: int = 24 * 3600
_TMP_CLEANUP_AGE: int = 3600
# Default SQLite busy timeout (ms) for cross-process writers.
_DEFAULT_BUSY_TIMEOUT_MS: int = 5_000
# Checksum read block size, large enough to amortize syscalls on big files.
_CHECKSUM_CHUNK_BYTES: int = 1024 * 1024

# Serialize catalog (re)initialization across ArrowIpcCache instances in this
# process. The constructor runs schema DDL + a BEGIN IMMEDIATE migration on a
# fresh per-instance connection; two threads doing that concurrently on the
# same SQLite file reliably hit SQLITE_BUSY "database is locked", which a
# busy_timeout will not retry for a write-upgrade race. The per-instance
# self._lock cannot coordinate threads that each hold their own instance, so a
# shared module-level construction lock does. Cross-process safety stays on
# WAL + busy_timeout for the data-path connections; this lock closes the
# same-process constructor race deterministically.
_INIT_CATALOG_LOCK: threading.RLock = threading.RLock()


# One prepared day partition: UTC date key, built table, content digest.
class _DayGroup(NamedTuple):
    date: str
    table: pa.Table
    digest: str


# A generation superseded by commit: unlink its file and drop its catalog row.
class _OrphanedFile(NamedTuple):
    file_id: int
    path: Path


# Writable state shared by the single-commit pipeline: the open catalog
# connection, the series identity, and the generations queued for GC.
class _CommitContext(NamedTuple):
    conn: sqlite3.Connection
    key: CacheKey
    spec: DatasetSpec
    key_id: int
    orphaned: list[_OrphanedFile]


# Catalog DDL, hoisted out of __init__; runs under executescript (each
# statement implicit-commits) before the migration below.
_CATALOG_SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
CREATE TABLE IF NOT EXISTS schema_migrations (
    version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS cache_keys (
    id INTEGER PRIMARY KEY,
    key_hash TEXT NOT NULL UNIQUE,
    canonical_key TEXT NOT NULL UNIQUE,
    dataset TEXT NOT NULL,
    schema_version INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS data_files (
    id INTEGER PRIMARY KEY,
    key_id INTEGER NOT NULL REFERENCES cache_keys(id) ON DELETE CASCADE,
    partition_date TEXT NOT NULL,
    generation TEXT NOT NULL,
    path TEXT NOT NULL UNIQUE,
    min_ts_ns INTEGER NOT NULL,
    max_ts_ns INTEGER NOT NULL,
    rows INTEGER NOT NULL,
    bytes INTEGER NOT NULL,
    checksum TEXT NOT NULL,
    schema_fingerprint TEXT NOT NULL,
    content_digest TEXT,
    active INTEGER NOT NULL DEFAULT 1,
    committed_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS active_partition
    ON data_files(key_id, partition_date) WHERE active=1;
CREATE INDEX IF NOT EXISTS data_file_range
    ON data_files(key_id, active, min_ts_ns, max_ts_ns);
CREATE TABLE IF NOT EXISTS coverage_segments (
    id INTEGER PRIMARY KEY,
    key_id INTEGER NOT NULL REFERENCES cache_keys(id) ON DELETE CASCADE,
    start_ns INTEGER NOT NULL,
    end_ns INTEGER NOT NULL,
    fresh_until_ns INTEGER,
    outcome TEXT NOT NULL CHECK(outcome IN ('data', 'empty')),
    CHECK(start_ns <= end_ns)
);
CREATE INDEX IF NOT EXISTS coverage_lookup
    ON coverage_segments(key_id, start_ns, end_ns);
CREATE TABLE IF NOT EXISTS reference_files (
    id INTEGER PRIMARY KEY,
    key_id INTEGER NOT NULL REFERENCES cache_keys(id) ON DELETE CASCADE,
    path TEXT NOT NULL UNIQUE,
    checksum TEXT NOT NULL,
    schema_fingerprint TEXT NOT NULL,
    fresh_until_ns INTEGER,
    active INTEGER NOT NULL DEFAULT 1,
    committed_at TEXT NOT NULL
);
"""


class ArrowIpcCache:
    """Single-writer Arrow IPC cache with a SQLite metadata catalog."""

    _CATALOG_VERSION = 1

    # ------------------------------------------------------------ construction
    def __init__(
        self, cache_dir: str | Path, *, busy_timeout_ms: int = _DEFAULT_BUSY_TIMEOUT_MS
    ):
        self.root = Path(cache_dir) / "arrow_ipc_v1"
        self.data_dir = self.root / "data"
        self.db_path = self.root / "catalog.sqlite"
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._busy_timeout_ms = busy_timeout_ms
        with _INIT_CATALOG_LOCK:
            self._init_catalog()
        self.cleanup_temporary_files()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=self._busy_timeout_ms / 1000)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms}")
        return conn

    def _init_catalog(self) -> None:
        with self._connect() as conn:
            conn.executescript(_CATALOG_SCHEMA)
            self._migrate_catalog(conn)

    def _migrate_catalog(self, conn: sqlite3.Connection) -> None:
        """Bring an existing predecessor catalog up to this version's schema."""
        # Migrate catalogs created before content_digest existed: legacy rows
        # stay NULL and simply never match an incoming digest, so legacy
        # partitions degrade to always-rewrite (correct, just not idempotent)
        # until re-published. The check and ALTER run under one write
        # transaction: a shared root is opened concurrently by many
        # checkouts, and holding the lock from before the column check lets
        # a second constructor re-check the already-migrated schema instead
        # of racing into a duplicate-column error.
        conn.execute("BEGIN IMMEDIATE")
        columns = [
            row["name"]
            for row in conn.execute("PRAGMA table_info(data_files)").fetchall()
        ]
        if "content_digest" not in columns:
            conn.execute("ALTER TABLE data_files ADD COLUMN content_digest TEXT")
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (self._CATALOG_VERSION, datetime.now(UTC).isoformat()),
        )
        conn.commit()

    # ---------------------------------------------------------------- keying
    @overload
    def _key_id(
        self, conn: sqlite3.Connection, key: CacheKey, *, create: Literal[True] = True
    ) -> int:
        pass

    @overload
    def _key_id(
        self,
        conn: sqlite3.Connection,
        key: CacheKey,
        *,
        create: Literal[False],
    ) -> int | None:
        pass

    def _key_id(
        self, conn: sqlite3.Connection, key: CacheKey, *, create: bool = True
    ) -> int | None:
        """Catalog row id for *key*; created on first write when ``create``."""
        row = conn.execute(
            "SELECT id FROM cache_keys WHERE key_hash=?", (key.digest,)
        ).fetchone()
        if row:
            return int(row["id"])
        if not create:
            return None
        conn.execute(
            """INSERT INTO cache_keys(key_hash, canonical_key, dataset, schema_version, created_at)
               VALUES (?, ?, ?, ?, ?)""",
            (
                key.digest,
                key.canonical_json,
                key.dataset,
                key.schema_version,
                datetime.now(UTC).isoformat(),
            ),
        )
        return int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])

    # ----------------------------------------------------------- payload primitives
    @staticmethod
    def _ns(value) -> int:
        """Canonical int64 ns from a naive or UTC-aware timestamp bound."""
        ts = pd.Timestamp(value)
        if ts.tzinfo is None:
            return int(ts.as_unit("ns").value)
        return int(ts.tz_convert("UTC").tz_localize(None).as_unit("ns").value)

    @staticmethod
    def _schema_fingerprint(table: pa.Table) -> str:
        return hashlib.sha256(str(table.schema).encode()).hexdigest()

    @staticmethod
    def _content_digest(table: pa.Table) -> str:
        """Deterministic hash of a normalized table's complete content.

        Used as the idempotent-skip test: two writes with equal digests produce
        byte-identical partitions, so a recommit of identical content is a
        no-op. The hash covers a full IPC serialization of the combined-chunk
        table — including dictionary-encoded column values, which plain buffer
        hashing omits — so distinct content (category tables, nulls, values)
        can never collide on the same digest.
        """
        table = table.combine_chunks()
        sink = pa.BufferOutputStream()
        with ipc.new_stream(sink, table.schema) as writer:
            writer.write_table(table)
        return hashlib.sha256(sink.getvalue()).hexdigest()

    @staticmethod
    def _checksum(path: Path) -> str:
        digest = hashlib.sha256()
        with path.open("rb") as fh:
            for block in iter(lambda: fh.read(_CHECKSUM_CHUNK_BYTES), b""):
                digest.update(block)
        return digest.hexdigest()

    @staticmethod
    def _empty_like(table: pa.Table | None = None) -> pa.Table:
        return table.slice(0, 0) if table is not None else pa.table({})

    @staticmethod
    def _table_to_frame(table: pa.Table) -> pd.DataFrame:
        return table.to_pandas(date_as_object=False)

    def _read_file(self, path: Path) -> pa.Table:
        with pa.memory_map(str(path), "r") as source:
            return ipc.open_file(source).read_all()

    def _write_table(self, path: Path, table: pa.Table) -> tuple[int, str, str]:
        """Write *table* atomically (tmp + fsync + rename); return (bytes, checksum,
        schema_fingerprint)."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        # zstd-3 per-buffer compression: ~4x on quote rows at negligible write
        # cost; per-file codec, so mixed-codec catalogs read transparently.
        options = ipc.IpcWriteOptions(compression=pa.Codec("zstd", 3))
        with (
            pa.OSFile(str(tmp), "wb") as sink,
            ipc.new_file(sink, table.schema, options=options) as writer,
        ):
            writer.write_table(table)
        with tmp.open("rb") as fh:
            os.fsync(fh.fileno())
        if os.environ.get("QI_CACHE_VERIFY_WRITE") == "1":
            # Debug writer self-check: parse the tmp back before publishing.
            # Off by default — fsync + atomic rename already guard crash
            # safety; integrity lives in validate().
            with pa.memory_map(str(tmp), "r") as source:
                ipc.open_file(source).read_all()
        tmp.replace(path)
        return (
            path.stat().st_size,
            self._checksum(path),
            self._schema_fingerprint(table),
        )

    def _normalise_table(self, table: pa.Table, spec: DatasetSpec) -> pa.Table:
        """Validate, canonicalize timestamps, sort, and deduplicate row identity."""
        spec.validate(table)
        frame = self._table_to_frame(table)
        ts = pd.to_datetime(frame[spec.timestamp_column], utc=True)
        frame[spec.timestamp_column] = ts
        frame = frame.sort_values(spec.timestamp_column)
        frame = frame.drop_duplicates(list(spec.identity_columns), keep="last")
        return pa.Table.from_pandas(frame, preserve_index=False)

    def _partition_path(self, key: CacheKey, date: str, generation: str) -> Path:
        return self.data_dir / key.digest / f"date={date}" / f"{generation}.arrow"

    # ---------------------------------------------------------- coverage model
    @staticmethod
    def _covered_segments(
        conn: sqlite3.Connection,
        key_id: int,
        now_ns: int,
        outcomes: Iterable[str],
    ) -> list[sqlite3.Row]:
        """Coverage segments of the given outcomes with non-expired freshness."""
        # Canonicalize: known outcomes only, deduplicated, both when empty. The
        # source iterable may be one-shot, so it is materialized once before the
        # membership probes below.
        candidates = tuple(outcomes)
        selected = tuple(o for o in _OUTCOMES if o in candidates) or _OUTCOMES
        placeholders = ",".join("?" * len(selected))
        # The SQL varies only in the count of parametrized placeholders; every
        # value is passed as a bound parameter, so there is no injection surface.
        return conn.execute(
            f"""SELECT start_ns, end_ns FROM coverage_segments
                WHERE key_id=? AND outcome IN ({placeholders})
                  AND (fresh_until_ns IS NULL OR fresh_until_ns >= ?)
                ORDER BY start_ns""",  # noqa: S608
            (key_id, *selected, now_ns),
        ).fetchall()

    @staticmethod
    def _coverage_gaps(
        rows: list[sqlite3.Row], start_ns: int, end_ns: int
    ) -> list[tuple[int, int]]:
        """Uncovered subranges of [start_ns, end_ns] after subtracting ascending
        inclusive *rows*; an empty list means the range is fully covered."""
        if end_ns < start_ns:
            return []
        gaps: list[tuple[int, int]] = []
        cursor = start_ns
        for row in rows:
            seg_start, seg_end = int(row["start_ns"]), int(row["end_ns"])
            if seg_end < cursor:
                continue
            if seg_start > cursor:
                if seg_start > end_ns:
                    break
                gaps.append((cursor, min(end_ns, seg_start - 1)))
            cursor = max(cursor, seg_end + 1)
            if cursor > end_ns:
                break
        if cursor <= end_ns:
            gaps.append((cursor, end_ns))
        return gaps

    def _coalesce_coverage(self, conn: sqlite3.Connection, key_id: int) -> None:
        """Merge adjacent equal-outcome/freshness coverage segments into one."""
        rows = conn.execute(
            """SELECT start_ns, end_ns, fresh_until_ns, outcome FROM coverage_segments
               WHERE key_id=? ORDER BY outcome, fresh_until_ns, start_ns""",
            (key_id,),
        ).fetchall()
        # Merge adjacent segments that share outcome and freshness; the +1 ns
        # adjacency keeps inclusive ranges contiguous at nanosecond precision.
        merged: list[tuple[int, int, int | None, str]] = []
        for row in rows:
            current = (
                int(row["start_ns"]),
                int(row["end_ns"]),
                row["fresh_until_ns"],
                row["outcome"],
            )
            if (
                merged
                and merged[-1][3] == current[3]
                and merged[-1][2] == current[2]
                and current[0] <= merged[-1][1] + 1
            ):
                prior = merged[-1]
                merged[-1] = (prior[0], max(prior[1], current[1]), prior[2], prior[3])
            else:
                merged.append(current)
        conn.execute("DELETE FROM coverage_segments WHERE key_id=?", (key_id,))
        conn.executemany(
            "INSERT INTO coverage_segments(key_id, start_ns, end_ns, fresh_until_ns, outcome) VALUES (?, ?, ?, ?, ?)",
            [(key_id, *item) for item in merged],
        )

    def _active_partition_row(
        self, conn: sqlite3.Connection, key_id: int, date: str
    ) -> sqlite3.Row | None:
        """Catalog row for the active partition of one key/date, without reading."""
        return conn.execute(
            "SELECT * FROM data_files WHERE key_id=? AND partition_date=? AND active=1",
            (key_id, date),
        ).fetchone()

    # ------------------------------------------------------------- commit path
    def _build_day_groups(
        self, normal: pa.Table | None, spec: DatasetSpec
    ) -> list[_DayGroup]:
        """Split a normalized table into per-UTC-day partitions (prepared ahead of
        the write lock); empty list when *normal* is None (empty-outcome commit)."""
        groups: list[_DayGroup] = []
        if normal is None:
            return groups
        frame = self._table_to_frame(normal)
        # The normalized column is already tz-aware; grouping by its UTC
        # calendar day gives the immutable per-day partition bucketing.
        for date, group in frame.groupby(
            frame[spec.timestamp_column].dt.strftime("%Y-%m-%d"), sort=False
        ):
            new_table = pa.Table.from_pandas(group, preserve_index=False)
            groups.append(
                _DayGroup(str(date), new_table, self._content_digest(new_table))
            )
        return groups

    def _should_skip(
        self,
        previous: sqlite3.Row | None,
        previous_path: Path | None,
        incoming_fingerprint: str | None,
        incoming_digest: str,
    ) -> bool:
        """Idempotent skip (re-checked under the lock): rewrite nothing when the
        replacement would be byte-identical — the active partition file is
        present, its schema fingerprint matches the incoming schema, and its
        content digest equals the incoming table's. Content equality (not range
        coverage) is the gate: coverage records that a fetch range was sorted
        successfully, not which rows it returned, so it can never authorize
        skipping rows a partition does not contain. A covered-but-missing
        partition is NOT skipped, so it is rewritten rather than reading empty.
        Legacy rows with a NULL digest never match and always rewrite until
        re-published."""
        return (
            previous is not None
            and previous_path is not None
            and previous["schema_fingerprint"] == incoming_fingerprint
            and previous["content_digest"] == incoming_digest
        )

    def _withdraw_lost_day_coverage(self, ctx: _CommitContext, date_str: str) -> None:
        """Withdraw a lost day's portion of each overlapping data coverage segment.

        The day's file was lost (deleted or validated away), so this replacement
        holds only the incoming rows; only the lost day's slice of each segment is
        removed, keeping healthy neighbor days (a single fetch spans several days'
        partitions) covered and preserving freshness. Coalesce re-merges later.
        """
        conn, key_id = ctx.conn, ctx.key_id
        day_start_ns = self._ns(
            pd.Timestamp(datetime.fromisoformat(date_str), tz="UTC")
        )
        day_end_ns = day_start_ns + _NS_PER_DAY - 1
        lost = conn.execute(
            """SELECT id, start_ns, end_ns, fresh_until_ns
               FROM coverage_segments WHERE key_id=? AND outcome='data'
               AND start_ns <= ? AND end_ns >= ?""",
            (key_id, day_end_ns, day_start_ns),
        ).fetchall()
        for lost_row in lost:
            seg_start = int(lost_row["start_ns"])
            seg_end = int(lost_row["end_ns"])
            fresh = lost_row["fresh_until_ns"]
            conn.execute("DELETE FROM coverage_segments WHERE id=?", (lost_row["id"],))
            if seg_start < day_start_ns:
                conn.execute(
                    """INSERT INTO coverage_segments(
                       key_id, start_ns, end_ns, fresh_until_ns, outcome)
                       VALUES (?, ?, ?, ?, 'data')""",
                    (
                        key_id,
                        seg_start,
                        min(seg_end, day_start_ns - 1),
                        fresh,
                    ),
                )
            if seg_end > day_end_ns:
                conn.execute(
                    """INSERT INTO coverage_segments(
                       key_id, start_ns, end_ns, fresh_until_ns, outcome)
                       VALUES (?, ?, ?, ?, 'data')""",
                    (
                        key_id,
                        max(seg_start, day_end_ns + 1),
                        seg_end,
                        fresh,
                    ),
                )

    def _merge_with_previous(
        self, previous_path: Path, new_table: pa.Table, spec: DatasetSpec
    ) -> pa.Table:
        """Grow a still-valid generation with incoming rows, re-normalized."""
        merged = pa.concat_tables(
            [self._read_file(previous_path), new_table],
            promote_options="default",
        )
        return self._normalise_table(merged, spec)

    def _publish_partition(
        self, ctx: _CommitContext, date_str: str, merged: pa.Table
    ) -> None:
        """Write one day's partition as a fresh generation and switch the catalog
        to it atomically: the new file is written, the previous active row is
        deactivated, and the new row is inserted, all inside the caller's open
        transaction, so readers never observe a partial switch."""
        conn, key, spec, key_id = ctx.conn, ctx.key, ctx.spec, ctx.key_id
        generation = uuid.uuid4().hex
        path = self._partition_path(key, date_str, generation)
        byte_count, checksum, fingerprint = self._write_table(path, merged)
        ts = pd.to_datetime(
            self._table_to_frame(merged)[spec.timestamp_column], utc=True
        )
        conn.execute(
            "UPDATE data_files SET active=0 WHERE key_id=? AND partition_date=? AND active=1",
            (key_id, date_str),
        )
        conn.execute(
            """INSERT INTO data_files(key_id, partition_date, generation, path, min_ts_ns, max_ts_ns,
               rows, bytes, checksum, schema_fingerprint, content_digest, active, committed_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?)""",
            (
                key_id,
                date_str,
                generation,
                str(path.relative_to(self.root)),
                int(ts.min().value),
                int(ts.max().value),
                merged.num_rows,
                byte_count,
                checksum,
                fingerprint,
                self._content_digest(merged),
                datetime.now(UTC).isoformat(),
            ),
        )

    def _commit_day(
        self,
        ctx: _CommitContext,
        date_str: str,
        new_table: pa.Table,
        incoming_digest: str,
        incoming_fingerprint: str | None,
    ) -> None:
        """Prepare-and-publish one day partition inside the caller's transaction."""
        conn, key_id = ctx.conn, ctx.key_id
        previous = self._active_partition_row(conn, key_id, date_str)
        previous_path = None
        if previous is not None:
            prior_path = self.root / previous["path"]
            if prior_path.exists():
                previous_path = prior_path
        if self._should_skip(
            previous, previous_path, incoming_fingerprint, incoming_digest
        ):
            return
        if previous is not None and previous_path is None:
            self._withdraw_lost_day_coverage(ctx, date_str)
        merged = (
            self._merge_with_previous(previous_path, new_table, ctx.spec)
            if previous_path is not None
            else new_table
        )
        self._publish_partition(ctx, date_str, merged)
        if previous is None:
            return
        if previous_path is None:
            # The old row's file was already confirmed absent, so the deactivated
            # record is dead history: prune it now instead of leaving it for the
            # maintenance sweep.
            conn.execute("DELETE FROM data_files WHERE id=?", (previous["id"],))
        else:
            ctx.orphaned.append(_OrphanedFile(int(previous["id"]), previous_path))

    def _record_coverage(
        self,
        ctx: _CommitContext,
        ranges: list[
            tuple[datetime | pd.Timestamp | str, datetime | pd.Timestamp | str]
        ],
        fresh_until: datetime | pd.Timestamp | str | None,
        normal: pa.Table | None,
    ) -> None:
        """Insert all declared covered ranges (outcome-aware), then coalesce."""
        conn, key_id = ctx.conn, ctx.key_id
        expiry = self._ns(fresh_until) if fresh_until is not None else None
        outcome = "data" if normal is not None else "empty"
        conn.executemany(
            "INSERT INTO coverage_segments(key_id, start_ns, end_ns, fresh_until_ns, outcome) VALUES (?, ?, ?, ?, ?)",
            [
                (key_id, self._ns(start), self._ns(end), expiry, outcome)
                for start, end in ranges
            ],
        )
        self._coalesce_coverage(conn, key_id)

    @staticmethod
    def _unlink_orphaned(
        conn: sqlite3.Connection, orphaned: list[_OrphanedFile]
    ) -> None:
        """Unlink superseded generation files after commit; drop rows only on
        confirmed success."""
        for file_id, path in orphaned:
            try:
                path.unlink()
                # The old file is confirmed gone: its inactive catalog row is dead
                # history and is dropped with it, so supersede does not accumulate
                # dead records. On unlink failure the row stays, so the
                # maintenance sweep can retry the remove later.
                conn.execute("DELETE FROM data_files WHERE id=?", (file_id,))
            except OSError:
                continue

    def commit_timeseries(
        self,
        key: CacheKey,
        spec: DatasetSpec,
        table: pa.Table | None,
        covered_ranges: Iterable[
            tuple[datetime | pd.Timestamp | str, datetime | pd.Timestamp | str]
        ],
        *,
        fresh_until: datetime | pd.Timestamp | str | None = None,
    ) -> None:
        """Atomically index day files and exact provider-success coverage."""
        ranges = list(covered_ranges)
        normal = (
            self._normalise_table(table, spec)
            if table is not None and table.num_rows
            else None
        )
        incoming_fingerprint = (
            self._schema_fingerprint(normal) if normal is not None else None
        )
        # Prepare phase (outside the write lock): normalize, group rows by UTC
        # day, and build each day's table. This pandas-heavy work is the
        # dominant per-partition cost, so it runs without holding the
        # single-writer lock to let concurrent writers overlap it.
        day_groups = self._build_day_groups(normal, spec)
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            key_id = self._key_id(conn, key)
            orphaned: list[_OrphanedFile] = []
            ctx = _CommitContext(conn, key, spec, key_id, orphaned)
            for date_str, new_table, incoming_digest in day_groups:
                self._commit_day(
                    ctx, date_str, new_table, incoming_digest, incoming_fingerprint
                )
            self._record_coverage(ctx, ranges, fresh_until, normal)
            conn.commit()
            self._unlink_orphaned(conn, orphaned)
            conn.commit()

    # ----------------------------------------------------------------- reads
    def missing_ranges(
        self,
        key: CacheKey,
        start: datetime | pd.Timestamp | str,
        end: datetime | pd.Timestamp | str,
        outcomes: Iterable[str] = ("data", "empty"),
    ) -> list[tuple[pd.Timestamp, pd.Timestamp]]:
        start_ns, end_ns = self._ns(start), self._ns(end)
        with self._connect() as conn:
            key_id = self._key_id(conn, key, create=False)
            if key_id is None:
                return [(from_ns(start_ns), from_ns(end_ns))]
            now_ns = self._ns(pd.Timestamp.now(tz="UTC"))
            rows = self._covered_segments(conn, key_id, now_ns, outcomes)
        return [
            (from_ns(gap_start), from_ns(gap_end))
            for gap_start, gap_end in self._coverage_gaps(rows, start_ns, end_ns)
        ]

    def is_covered(
        self,
        key: CacheKey,
        start: datetime | pd.Timestamp | str,
        end: datetime | pd.Timestamp | str,
        outcomes: Iterable[str] = ("data", "empty"),
    ) -> bool:
        return not self.missing_ranges(key, start, end, outcomes=outcomes)

    def _covered_in(
        self,
        conn: sqlite3.Connection,
        key_id: int,
        start_ns: int,
        end_ns: int,
        outcomes: Iterable[str] = ("data", "empty"),
    ) -> bool:
        """Whether *key_id*'s coverage fully spans ``[start_ns, end_ns]``.

        The connection-scoped form of :meth:`is_covered`: a reader that has
        already resolved a key and its partitions asks the coverage question on
        the connection it holds instead of opening another one.
        """
        now_ns = self._ns(pd.Timestamp.now(tz="UTC"))
        segments = self._covered_segments(conn, key_id, now_ns, outcomes)
        return not any(True for _ in self._coverage_gaps(segments, start_ns, end_ns))

    def coverage_envelope(
        self, key: CacheKey
    ) -> tuple[pd.Timestamp | None, pd.Timestamp | None]:
        """Earliest/latest covered stamp for *key* (min/max of its cover segments).

        Returns ``(None, None)`` when *key* has no coverage rows yet. This is the
        public envelope accessor so dataset facades never reach into the
        catalog connection/keying internals.
        """
        with self._connect() as conn:
            key_id = self._key_id(conn, key, create=False)
            if key_id is None:
                return None, None
            row = conn.execute(
                "SELECT MIN(start_ns) AS start_ns, MAX(end_ns) AS end_ns "
                "FROM coverage_segments WHERE key_id=?",
                (key_id,),
            ).fetchone()
        if row["start_ns"] is None:
            return None, None
        return from_ns(int(row["start_ns"])), from_ns(int(row["end_ns"]))

    def _collect_active_span(
        self,
        conn: sqlite3.Connection,
        key_id: int,
        start_ns: int,
        end_ns: int,
    ) -> list[pa.Table] | None:
        """Read active partition files overlapping a key/range, resyncing on race.

        A concurrent supersede can unlink the file a catalog snapshot points at
        before it is opened (publication is rename-then-catalog, and GC unlinks
        the superseded file immediately after). On a vanished file, re-query the
        current active set and read that — the fully-published new data, which
        is what a lock-free read may legitimately return — a bounded number of
        times, so a reader never surfaces a partial or temp artifact.
        """
        query = (
            "SELECT path FROM data_files WHERE key_id=? AND active=1 "
            "AND max_ts_ns >= ? AND min_ts_ns <= ? ORDER BY partition_date"
        )
        for _attempt in range(_RACE_RESYNC_ATTEMPTS):
            rows = conn.execute(query, (key_id, start_ns, end_ns)).fetchall()
            tables: list[pa.Table] = []
            ok = True
            for row in rows:
                path = self.root / row["path"]
                try:
                    # Open directly: a file that vanished since the catalog query
                    # raises here, exactly like one vanishing mid-open, and the
                    # attempt is discarded for the next (newer) catalog snapshot,
                    # which points at the fully-published replacement generation.
                    tables.append(self._read_file(path))
                except OSError:
                    ok = False
                    break
            if ok:
                return tables
        # Every attempt raced a concurrent supersede: signal the miss instead of
        # returning the partial tables opened before the failure, so callers can
        # never treat a raced read as a covered cache hit.
        return None

    def read_range(
        self,
        key: CacheKey,
        spec: DatasetSpec,
        start: datetime | pd.Timestamp | str,
        end: datetime | pd.Timestamp | str,
        columns: Iterable[str] | None = None,
    ) -> CacheRead | None:
        start_ns, end_ns = self._ns(start), self._ns(end)
        # One catalog connection answers every question this read asks (key
        # identity, the active partitions, and the coverage claim). Opening a
        # connection per question costs more than the queries themselves once a
        # backtest does thousands of reads, and none of the answers depend on the
        # others changing.
        with self._connect() as conn:
            key_id = self._key_id(conn, key, create=False)
            if key_id is None:
                return None
            tables = self._collect_active_span(conn, key_id, start_ns, end_ns)
            if tables is None:
                # Every read attempt raced a concurrent supersede: this is an
                # explicit miss that must not be treated as covered, so callers
                # fetch or retry instead of trusting partial data. The next read
                # observes the settled, fully-published state.
                return CacheRead(self._empty_like(), False)
            if not tables:
                # No partition materialized: only a span whose coverage is
                # entirely empty-outcome is a legitimate covered empty (a
                # no-quote day never writes a file). If data-outcome coverage
                # exists without any file (e.g. a partition validate()
                # deactivated), this is a miss, not a covered empty — never serve
                # loss as an empty cache hit.
                return CacheRead(
                    self._empty_like(),
                    self._covered_in(
                        conn, key_id, start_ns, end_ns, outcomes=("empty",)
                    ),
                )
            covered = self._covered_in(conn, key_id, start_ns, end_ns)
        table = (
            tables[0]
            if len(tables) == 1
            else pa.concat_tables(tables, promote_options="default")
        )
        # Everything below stays in Arrow: the window filter is a compute pass
        # over shared buffers and the column projection is a view, so a read
        # hands back the decoded table itself rather than re-encoding it through
        # pandas. Converting to pandas here and back was the single largest cost
        # of a cached backtest — the frames it produced were already sorted,
        # unique and UTC-normalized, so the round trip rebuilt the exact table
        # it started from at a per-row pandas price.
        #
        # Sort and de-duplication are NOT redone here because the write path
        # already guarantees them: ``_normalise_table`` sorts by the timestamp
        # column and drops duplicate row identities before commit, and
        # ``_build_day_groups`` only ever re-partitions that normalized table, so
        # every partition file is sorted and carries a globally unique identity
        # (partitions are read in ``partition_date`` order). A spec whose
        # identity is broader than its timestamp cannot rely on that, so it takes
        # the normalizing path instead.
        if tuple(spec.identity_columns) == (spec.timestamp_column,):
            table = self._window_table(table, spec.timestamp_column, start_ns, end_ns)
        else:
            table = self._normalise_window(
                table, spec, start_ns, end_ns, columns=columns
            )
            columns = None
        if columns is not None:
            selected = [name for name in columns if name in table.column_names]
            table = table.select(selected)
        return CacheRead(table, covered)

    @staticmethod
    def _stamp_ns_view(column: pa.ChunkedArray) -> np.ndarray | None:
        """A timestamp column's values as an int64 UTC-ns view (``None`` if not).

        The cast reinterprets the existing buffer rather than rebuilding it, so
        the returned array shares memory with the cached table.
        """
        if not pa.types.is_timestamp(column.type):
            return None
        if column.type.tz not in (None, "UTC"):
            return None
        utc = (
            column
            if column.type.tz == "UTC"
            else column.cast(pa.timestamp(column.type.unit, tz="UTC"))
        )
        ns = utc.cast(pa.timestamp("ns", tz="UTC"))
        return np.asarray(pc.cast(ns, pa.int64()).to_numpy(zero_copy_only=False))

    def _window_table(
        self,
        table: pa.Table,
        timestamp_column: str,
        start_ns: int,
        end_ns: int,
    ) -> pa.Table:
        """Restrict a table to ``[start_ns, end_ns]`` on its stamp column."""
        stamp_ns = self._stamp_ns_view(table.column(timestamp_column))
        if stamp_ns is None:
            # Non-timestamp stamp (or a foreign timezone): normalize through
            # pandas, which is the one path that can reinterpret it.
            frame = self._table_to_frame(table)
            ts = pd.to_datetime(frame[timestamp_column], utc=True)
            mask = ts.to_numpy(dtype="datetime64[ns]").astype("int64")
            keep = (mask >= start_ns) & (mask <= end_ns)
            return table.filter(pa.array(keep))
        keep = (stamp_ns >= start_ns) & (stamp_ns <= end_ns)
        if keep.all():
            return table
        if not keep.any():
            return table.slice(0, 0)
        return table.filter(pa.array(keep))

    def _normalise_window(
        self,
        table: pa.Table,
        spec: DatasetSpec,
        start_ns: int,
        end_ns: int,
        *,
        columns: Iterable[str] | None = None,
    ) -> pa.Table:
        """Window a table whose row identity spans more than its timestamp.

        Keeps the full normalize (sort + de-duplicate by identity) because the
        write path's guarantee is stated per identity column, not per timestamp;
        the fast path above applies only when the two coincide.
        """
        frame = self._table_to_frame(table)
        stamps = frame[spec.timestamp_column]
        if isinstance(stamps.dtype, pd.DatetimeTZDtype):
            ts = (
                stamps if str(stamps.dtype.tz) == "UTC" else stamps.dt.tz_convert("UTC")
            )
        else:
            ts = pd.to_datetime(stamps, utc=True)
        ts_ns = ts.to_numpy(dtype="datetime64[ns]").astype("int64")
        frame = frame[(ts_ns >= start_ns) & (ts_ns <= end_ns)]
        frame = frame.sort_values(spec.timestamp_column).drop_duplicates(
            list(spec.identity_columns), keep="last"
        )
        if columns is not None:
            selected = [name for name in columns if name in frame.columns]
            frame = frame[selected]
        return pa.Table.from_pandas(frame, preserve_index=False)

    # ------------------------------------------------------------- references
    def put_reference(
        self,
        key: CacheKey,
        table: pa.Table,
        *,
        fresh_until: datetime | pd.Timestamp | str | None = None,
    ) -> None:
        if table.num_rows == 0:
            return
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            key_id = self._key_id(conn, key)
            generation = uuid.uuid4().hex
            path = self.data_dir / key.digest / "reference" / f"{generation}.arrow"
            _, checksum, fingerprint = self._write_table(path, table)
            conn.execute(
                "UPDATE reference_files SET active=0 WHERE key_id=? AND active=1",
                (key_id,),
            )
            conn.execute(
                """INSERT INTO reference_files(key_id, path, checksum, schema_fingerprint, fresh_until_ns, active, committed_at)
                   VALUES (?, ?, ?, ?, ?, 1, ?)""",
                (
                    key_id,
                    str(path.relative_to(self.root)),
                    checksum,
                    fingerprint,
                    self._ns(fresh_until) if fresh_until else None,
                    datetime.now(UTC).isoformat(),
                ),
            )
            conn.commit()

    def get_reference(self, key: CacheKey) -> pa.Table | None:
        with self._connect() as conn:
            key_id = self._key_id(conn, key, create=False)
            if key_id is None:
                return None
            row = conn.execute(
                "SELECT path FROM reference_files WHERE key_id=? AND active=1",
                (key_id,),
            ).fetchone()
        if not row:
            return None
        path = self.root / row["path"]
        return self._read_file(path) if path.exists() else None

    # ---------------------------------------------------------- maintenance/GC
    def clear(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM cache_keys")
            conn.commit()
        for path in self.data_dir.rglob("*.arrow"):
            with contextlib.suppress(OSError):
                path.unlink()

    def cleanup_temporary_files(self, older_than: float = _TMP_CLEANUP_AGE) -> int:
        """Remove temp files older than *older_than* seconds (default 1 hour).

        Only stale tmps are targeted so a concurrent writer's fresh in-flight
        tmp is never deleted mid-write — the delete-everything behavior caused
        a rename race with an active writer on a shared catalog.
        """
        removed = 0
        cutoff = time.time() - older_than
        for path in self.root.rglob("*.tmp"):
            try:
                if path.stat().st_mtime < cutoff:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed

    def reclaim_inactive_files(self, older_than: float = _INACTIVE_RECLAIM_AGE) -> int:
        """Reclaim inactive generations whose files are gone or stale and drop
        their catalog rows, so disk and catalog converge to the active set.

        The primary reclaim path is the on-supersede unlink in
        ``commit_timeseries``; this sweep is the catch-all for files that could
        not be unlinked there (e.g. an open file on platforms that refuse
        unlink). A catalog row is deleted only when its file is confirmed
        absent (already missing or successfully unlinked); on any other
        unlink failure the row is retained so a later sweep can retry. Only
        ``active=0`` files older than the threshold are touched, so a
        concurrent commit's brand-new inactive supersession is never snatched
        from under an active writer.
        """
        removed = 0
        cutoff = time.time() - older_than
        pruned: list[int] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, path FROM data_files WHERE active=0"
            ).fetchall()
            for row in rows:
                path = self.root / row["path"]
                file_id = int(row["id"])
                if not path.exists():
                    # The file is confirmed gone: the row is dead history.
                    pruned.append(file_id)
                elif path.stat().st_mtime < cutoff:
                    try:
                        path.unlink()
                        removed += 1
                        pruned.append(file_id)
                    except OSError:
                        continue  # keep the row so a later sweep can retry
            if pruned:
                conn.executemany(
                    "DELETE FROM data_files WHERE id=?",
                    [(file_id,) for file_id in pruned],
                )
                conn.commit()
        return removed

    def validate(self) -> list[str]:
        """Return invalid active file paths and deactivate them in the catalog."""
        bad: list[str] = []
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, path, checksum FROM data_files WHERE active=1"
            ).fetchall()
            for row in rows:
                path = self.root / row["path"]
                try:
                    if not path.exists() or self._checksum(path) != row["checksum"]:
                        raise OSError("missing or checksum mismatch")
                    self._read_file(path)
                except Exception:
                    bad.append(str(path))
                    conn.execute(
                        "UPDATE data_files SET active=0 WHERE id=?", (row["id"],)
                    )
            conn.commit()
        return bad

    # --------------------------------------------------------------- stats/purge
    @staticmethod
    def _summarize(row: sqlite3.Row) -> dict[str, int | float]:
        """Public stats shape for one aggregate catalog row."""
        return {
            "entries": int(row["entries"]),
            "rows": int(row["rows"]),
            "size_mb": int(row["bytes"]) / (1024 * 1024),
        }

    def stats(self) -> dict[str, int | float]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT COUNT(*) entries, COALESCE(SUM(rows), 0) rows, COALESCE(SUM(bytes), 0) bytes FROM data_files WHERE active=1"
            ).fetchone()
        return self._summarize(row)

    def dataset_stats(self, dataset: str) -> dict[str, int | float]:
        """Return active-file statistics scoped to one dataset specification."""
        with self._connect() as conn:
            row = conn.execute(
                """SELECT COUNT(DISTINCT f.key_id) entries, COALESCE(SUM(f.rows), 0) rows,
                          COALESCE(SUM(f.bytes), 0) bytes
                   FROM data_files f JOIN cache_keys k ON k.id=f.key_id
                   WHERE f.active=1 AND k.dataset=?""",
                (dataset,),
            ).fetchone()
        return self._summarize(row)

    def purge_before(self, cutoff: datetime | pd.Timestamp | str) -> int:
        """Drop keys whose latest active time-series file predates *cutoff*."""
        cutoff_ns = self._ns(cutoff)
        with self._lock, self._connect() as conn:
            doomed = conn.execute(
                """SELECT k.id FROM cache_keys k
                   JOIN data_files f ON f.key_id=k.id AND f.active=1
                   GROUP BY k.id HAVING MAX(f.max_ts_ns) < ?""",
                (cutoff_ns,),
            ).fetchall()
            if not doomed:
                return 0
            ids = [int(row["id"]) for row in doomed]
            doomed_ids = set(ids)
            paths = [
                self.root / row["path"]
                for row in conn.execute(
                    "SELECT key_id, path FROM data_files"
                ).fetchall()
                if int(row["key_id"]) in doomed_ids
            ]
            conn.execute("BEGIN IMMEDIATE")
            conn.executemany(
                "DELETE FROM cache_keys WHERE id=?", [(key_id,) for key_id in ids]
            )
            conn.commit()
        for path in paths:
            with contextlib.suppress(OSError):
                path.unlink()
        return len(doomed)
