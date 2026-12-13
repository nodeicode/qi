"""Provider-agnostic in-memory bar store: a bounded ring per feed.

``MemBarsAggregator`` buckets live 1-minute bars from any ``BarSource`` into the
configured timeframe and stores one output-shaped row per settled bucket — for BOTH
adjustment keys (``"all"`` and ``"raw"``). The store is keyed by
:class:`~quant.data._shapes.Feed` (the ``(venue, symbol, datatype, cadence)``
identity the data port serves) and is a **capped ring per feed**: the oldest
settled bars are evicted once a feed reaches capacity, so memory stays bounded
no matter how long a stream runs. Historical correctness comes from REST seeds
(``seed``); live appends are as-traded, which equals ``all`` at the live edge
(Alpaca adjustment is backward-only — it rewrites bars *before* a corporate-action
ex-date, never the tail), so the same appended row is correct for both frames.
Two keys are kept deliberately: warmup seeds them from distinct REST fetches
(adjusted vs raw), so their history may legitimately differ; the live tail is the
same row appended to both.

Storage: fixed-capacity numpy column arrays per key + a head/count ring cursor —
append is an O(1) array store, not a DataFrame concat — materialised into a
DataFrame ONLY at the read boundary (``window``/``get``).  The write side is
called either by ``BarWorker``'s thread (live) or synchronously (tests); reads
snapshot the ring position then slice settled rows atomically (a bar is written
into its slot in one step, so a reader sees either the pre-append state or the
fully appended bar — never a partial row); producers and consumers share no
mutable state by contract (the writer owns the arrays, readers materialise
immutable DataFrames).

The aggregator is pure (no provider imports); the optional ``notify`` event lets a
writer signal read-side waiters without polling.
"""

from __future__ import annotations

import logging
import threading
from typing import Any

import numpy as np
import pandas as pd

from quant.data._shapes import BARS_COLUMNS, Feed, normalize_bars_frame
from quant.data.ws.protocols import MinuteBar
from quant.utils.time import INTERVAL_MINUTES

_LOG = logging.getLogger(__name__)

_RTH_START_MIN = 570  # 09:30 ET
_RTH_END_MIN = 960  # 16:00 ET

# Default settled-bar capacity per feed. A feed at capacity evicts its oldest
# bar on every append, so a continuously-streaming feed never grows past this
# bound — replacing the previous unbounded preallocation.
_DEFAULT_CAP = 1 << 16


class MemBarsAggregator:
    """Buckets live minute bars and stores settled rows per feed in a capped ring.

    Settled-bar invariant: a bucket is appended only when all of its minutes have
    arrived (finalize-on-last-minute), so no partially closed bar is ever served.
    Missing minutes drop the whole bucket instead of fabricating a bar. The RTH
    mask and UTC-naive microsecond normalization are applied at append time, so
    the read fast path is a bare slice with no re-finalization.

    The store key for a feed is the ``(symbol, cadence, adjustment)`` triple
    derived from the feed identity (see :meth:`_store_key`); the settled tail is
    the same row under both adjustment keys.
    """

    _MEM_COLS = BARS_COLUMNS

    def __init__(
        self, notify: threading.Event | None = None, *, cap: int = _DEFAULT_CAP
    ) -> None:
        # key = (symbol, cadence, adjustment) — derived from the feed identity
        # so a seed and a live append for the same feed land in one store.
        self._cap_ring: int = cap
        self._n: dict[tuple[str, str, str], int] = {}
        self._head: dict[tuple[str, str, str], int] = {}
        self._ts: dict[tuple[str, str, str], np.ndarray] = {}
        self._cols: dict[tuple[str, str, str], dict[str, np.ndarray]] = {}
        # per-key lock: serialises one key's row write vs. snapshot copies, so
        # a concurrent ``window`` never reads a row mixing one bar's timestamp
        # with another bar's columns (created beside the arrays in
        # ``_ensure_cap``).
        self._bar_locks: dict[tuple[str, str, str], threading.Lock] = {}
        # coverage[key] = (first stamp, last appended stamp) as int64 ns, UTC-naive.
        self._coverage: dict[tuple[str, str, str], tuple[int | None, int | None]] = {}
        # in-flight bucket per (symbol, interval): {ts, open, high, low, close,
        # volume, count} — never exposed to readers.
        self._buckets: dict[tuple[str, str], dict[str, Any]] = {}
        # raised on every write so read-side waiters need not poll.
        self.notify = notify
        # synced-frame cache: key -> (n_synced, head_synced, DataFrame | None).
        # The read boundary slices this instead of rebuilding the full frame
        # from arrays every time; appends invalidate it lazily by count + head.
        self._built: dict[
            tuple[str, str, str], tuple[int, int, pd.DataFrame | None]
        ] = {}

    # ── read side ─────────────────────────────────────────────────────────────
    def has(self, feed: Feed, adjustment: str = "all") -> bool:
        return self._n.get(self._store_key(feed, adjustment), 0) > 0

    def coverage(
        self, feed: Feed, adjustment: str = "all"
    ) -> tuple[pd.Timestamp | None, pd.Timestamp | None]:
        """Return the coverage envelope for *feed*'s *adjustment* store."""
        lo, hi = self._coverage.get(self._store_key(feed, adjustment), (None, None))
        if lo is None or hi is None:
            return None, None
        return pd.Timestamp(lo, unit="ns"), pd.Timestamp(hi, unit="ns")

    def newest_stamp_ns(self) -> int:
        """The newest appended settled-row stamp (naive-UTC ns) across every
        feed's store; 0 when no store holds rows yet. Best-effort telemetry
        read, never locking: each coverage write is a single atomic dict
        write in CPython.
        """
        newest = 0
        for _, hi in self._coverage.values():
            if hi is not None and hi > newest:
                newest = hi
        return newest

    def window(self, feed: Feed, start, end, adjustment: str = "all") -> pd.DataFrame:
        """Materialise the [start, end] window of *feed*'s *adjustment* store
        (clamped at the stored head/tail, exactly like a loc slice).  Always
        returns the output shape (Title cols + symbol, UTC-naive µs); empty
        when no overlap."""
        key = self._store_key(feed, adjustment)
        n = self._n.get(key, 0)
        if n == 0:
            return self._empty()
        frame = self._synced_frame(key)
        idx = frame.index
        a = int(idx.searchsorted(start, side="left"))
        b = int(idx.searchsorted(end, side="right"))
        if a >= b:
            return self._empty()
        return frame.iloc[a:b].copy()

    def _synced_frame(self, key: tuple[str, str, str]) -> pd.DataFrame:
        """Return the stored rows as a DataFrame.

        The frame is synced at write time (one tiny concat per settled bucket
        while below capacity), so the read boundary is a pure slice — never a
        full-materialise or rebuild. Once a feed is at ring capacity the append
        evicts the head, which changes head/n and invalidates the synced frame;
        the next read rebuilds from the ring (bounded by construction).
        """
        n = self._n[key]
        head = self._head.get(key, 0)
        built_n, built_head, built = self._built.get(key, (0, 0, None))
        if built is None or built_n != n or built_head != head:
            built = self._materialize(key)
            self._built[key] = (n, head, built)
        return built

    def _extend_built(
        self,
        key: tuple[str, str, str],
        ts_ns: int,
        cur: dict[str, Any],
        n_old: int,
        head_old: int,
    ) -> None:
        """Append one settled row to the synced frame (write-side sync).

        Only extends when the cached frame is up to date AND the append did not
        evict the ring head (an eviction invalidates — the next read rebuilds).
        """
        built_n, built_head, built = self._built.get(key, (0, 0, None))
        if built is None or built_n != n_old or built_head != head_old:
            self._built[key] = (0, 0, None)  # force rebuild next read
            return
        one = pd.DataFrame(
            {
                "Open": [cur["open"]],
                "High": [cur["high"]],
                "Low": [cur["low"]],
                "Close": [cur["close"]],
                "Volume": [cur["volume"]],
                "symbol": [str(key[0]).upper()],
            },
            index=pd.DatetimeIndex([pd.Timestamp(ts_ns, unit="ns")]).as_unit("us"),
        )
        self._built[key] = (
            self._n[key],
            self._head.get(key, 0),
            pd.concat([built, one]),
        )

    def _materialize(self, key: tuple[str, str, str]) -> pd.DataFrame:
        """Rebuild the DataFrame for *key* from the ring positions in logical
        (oldest→newest) order; frames are stamp-sorted because appends are
        monotonic and eviction removes from the head only."""
        cap = self._cap_ring
        with self._lock_for(key):
            head = self._head.get(key, 0)
            n = self._n[key]
            if n == 0:
                return self._empty()
            if head + n <= cap:
                rows = list(range(head, head + n))
            else:
                rows = list(range(head, cap)) + list(range(0, head + n - cap))
            # Copy ring positions, index and OHLCV in one lock hold so a row
            # never mixes one bar's timestamp with another bar's columns, and
            # build the DataFrame from the (copied, consistent) arrays after.
            ts = self._ts[key][rows]
            cols = self._cols[key]
            values = {
                "Open": cols["Open"][rows],
                "High": cols["High"][rows],
                "Low": cols["Low"][rows],
                "Close": cols["Close"][rows],
                "Volume": cols["Volume"][rows],
            }
        symbol = str(key[0]).upper()
        return pd.DataFrame(
            {
                **values,
                "symbol": np.full(n, symbol, dtype=object),
            },
            index=pd.DatetimeIndex(ts).as_unit("us"),
        )

    def get(
        self, feed: Feed, adjustment: str = "all"
    ) -> tuple[pd.DataFrame | None, tuple[pd.Timestamp | None, pd.Timestamp | None]]:
        """Backward-compatible accessor: (full materialised frame, coverage)."""
        key = self._store_key(feed, adjustment)
        n = self._n.get(key, 0)
        cov = self.coverage(feed, adjustment)
        if n == 0:
            return None, cov
        frame = self.window(
            feed,
            self._ts[key][self._head.get(key, 0)],
            self._ts[key][(self._head.get(key, 0) + n - 1) % self._cap_ring],
            adjustment,
        )
        return frame, cov

    # ── feed surface (the data port's bounded per-feed store) ──

    def _store_key(self, feed: Feed, adjustment: str) -> tuple[str, str, str]:
        """Map a feed to its underlying (symbol, cadence, adjustment) store.

        The live edge equals ``all`` (adjustment rewrites history, never the
        tail), so the store for a feed carries both keys and the tail is the
        same row under each.
        """
        if feed.datatype != "bars":
            raise ValueError(f"MemBars stores bars feeds only, got {feed.datatype!r}")
        return (feed.symbol, feed.cadence, adjustment)

    def seed_feed(self, feed: Feed, frame: pd.DataFrame, seed_end=None) -> None:
        """Seed a feed's store from history (REST/replay), per feed.

        Delegates to the authoritative :meth:`seed` span logic so a pre-open
        warmup tags the store through the next decision bar while the live
        stream supplies the edge.
        """
        self.seed(feed, frame, seed_end)

    def append_settled(
        self,
        feed: Feed,
        *,
        timestamp,
        open: float,
        high: float,
        low: float,
        close: float,
        volume: float,
    ) -> None:
        """Append one settled bar to a feed's store (stream write path).

        The row must already be a fully-formed bar for the feed's cadence;
        appending is an O(1) ring store — never a per-bar re-fetch or re-parse
        of source data. Reads therefore never see a partial bar: only settled
        bars are appended, atomically, to both adjustment frames (the live tail
        is the same row under ``all`` and ``raw``). Stale/duplicate stamps are
        ignored so re-connects stay idempotent. At capacity the oldest settled
        bar is evicted (bounded store); reads always see a contiguous settled
        window.
        """
        ts = pd.Timestamp(timestamp)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        ts_ns = ts.value
        for adjustment in ("all", "raw"):
            key = self._store_key(feed, adjustment)
            cap = self._cap_ring
            n = self._n.get(key, 0)
            head = self._head.get(key, 0)
            if n and self._ts[key][(head + n - 1) % cap] >= np.datetime64(ts_ns, "ns"):
                continue  # stale or duplicate — do not regress the store tail
            self._ensure_cap(key)
            with self._lock_for(key):
                n_old = self._n.get(key, 0)
                head_old = self._head.get(key, 0)
                if n_old == cap:
                    # Full ring: evict the oldest and overwrite its slot.
                    self._head[key] = (head_old + 1) % cap
                    n = n_old
                else:
                    n = n_old + 1
                head = self._head.get(key, 0)
                write = (head + n - 1) % cap
                self._ts[key][write] = ts_ns
                cols = self._cols[key]
                cols["Open"][write] = open
                cols["High"][write] = high
                cols["Low"][write] = low
                cols["Close"][write] = close
                cols["Volume"][write] = volume
                self._n[key] = n
            self._bump_cov(key, ts_ns)
            self._extend_built(
                key,
                ts_ns,
                {
                    "open": open,
                    "high": high,
                    "low": low,
                    "close": close,
                    "volume": volume,
                },
                n_old,
                head_old,
            )

    def feed_window(self, feed: Feed, start, end) -> pd.DataFrame:
        """Read a feed's ``[start, end]`` window (canonical shape).

        Returns exactly the canonical bars columns with naive-UTC timestamps,
        matching the backtest replay shape for the same feed.
        """
        frame = self.window(feed, start, end)
        return normalize_bars_frame(frame) if not frame.empty else frame

    # ── write side (single writer enforced by callers) ───────────────────────
    def seed(
        self, feed: Feed, frame: pd.DataFrame, seed_end=None, *, adjustment: str = "all"
    ) -> None:
        """Insert a REST frame that is authoritative for its span.

        Live-appended rows stamped <= ``seed_end`` are dropped on overlap so the
        REST span is exactly what get_historical_data returns today, and the ws
        tail owns everything newer. Idempotent: re-seeding replaces the frame.
        """
        merged = frame.copy()
        existing, _ = self.get(feed, adjustment)
        if existing is not None and not existing.empty and seed_end is not None:
            live_tail = existing[existing.index > pd.Timestamp(seed_end)]
            if not live_tail.empty:
                merged = pd.concat([merged, live_tail])
        merged = merged[~merged.index.duplicated(keep="last")].sort_index()
        self._from_frame(feed, merged, adjustment)

    def merge(
        self, feed: Feed, frame: pd.DataFrame, *, adjustment: str = "all"
    ) -> None:
        """Extend one feed's ring with rows (e.g. disk head rows that the memory
        store lacks after a repair) and widen the coverage envelope.  Unlike
        ``seed`` this never truncates existing rows; caller enforces the
        single-writer contract (BarWorker when a stream is running)."""
        if frame is None or frame.empty:
            return
        existing, _ = self.get(feed, adjustment)
        if existing is not None and not existing.empty:
            frame = pd.concat([existing, frame.copy()])
        merged = frame[~frame.index.duplicated(keep="last")].sort_index()
        self._from_frame(feed, merged, adjustment)

    def on_minute(self, bar: MinuteBar, interval: str = "15m") -> None:
        """Consume one settled 1-minute bar from a live stream.

        Buckets are keyed by the floored minute stamp (integer ns math — no
        pandas floor in the per-minute path); a bucket is finalized as soon as
        its minutes are all present (finalize-on-last-minute).  Stale minutes
        (older than the in-flight bucket) are ignored. A bar for an unknown
        aggregation cadence is dropped loudly — never bucketed as the default
        15-minute timeframe.
        """
        ts = pd.Timestamp(bar.timestamp)
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        ts_ns = ts.value
        try:
            minutes = self._interval_minutes(interval)
        except ValueError:
            _LOG.warning(
                "dropping %s bar: unknown aggregation cadence %r",
                bar.symbol,
                interval,
            )
            return
        step_ns = 60_000_000_000 * minutes
        bucket_ns = (ts_ns // step_ns) * step_ns
        key = (bar.symbol, interval)
        cur = self._buckets.get(key)
        if cur is None:
            self._buckets[key] = self._new_bucket(bucket_ns, bar)
            return
        if bucket_ns < cur["ts"]:
            return  # stale / duplicate minute — ignore
        if bucket_ns == cur["ts"]:
            cur["high"] = max(cur["high"], bar.high)
            cur["low"] = min(cur["low"], bar.low)
            cur["close"] = bar.close
            cur["volume"] += bar.volume
            cur["count"] += 1
            # Finalize as soon as the bucket's minutes are all present (its last
            # minute arrives at close + pipeline-delay): settle == REST's
            # publication boundary, so the closed-bar request is banked the
            # moment DATA_DELAY expires.
            if cur["count"] == minutes:
                self._finalize(bar.symbol, interval, cur)
                self._buckets.pop(key, None)
            return
        # Rollover: an unfinalized (partial / missing-minute) bucket is dropped.
        self._finalize(bar.symbol, interval, cur)
        self._buckets[key] = self._new_bucket(bucket_ns, bar)

    # ── internals ────────────────────────────────────────────────────────────
    @staticmethod
    def _interval_minutes(interval: str) -> int:
        """Minutes per aggregation bucket; unknown cadences raise.

        An unknown cadence means the stream producer and the aggregator disagree
        and must not fabricate a timeframe.
        """
        minutes = INTERVAL_MINUTES.get(interval)
        if minutes is None:
            raise ValueError(f"unknown bar aggregation cadence {interval!r}")
        return minutes

    @staticmethod
    def _new_bucket(bucket_ts_ns: int, bar: MinuteBar) -> dict[str, Any]:
        return {
            "ts": bucket_ts_ns,
            "open": bar.open,
            "high": bar.high,
            "low": bar.low,
            "close": bar.close,
            "volume": float(bar.volume),
            "count": 1,
        }

    def _finalize(self, symbol: str, interval: str, cur: dict[str, Any]) -> None:
        """Append a settled bucket to both adjustment stores for the feed."""
        n = self._interval_minutes(interval)
        if cur["count"] != n:
            # Missing minutes → drop the bucket, never fabricate a bar.
            return
        ts = pd.Timestamp(cur["ts"], unit="ns")
        if not self._is_rth(ts):
            # Extended-hours buckets are dropped (get_historical_data output is
            # RTH-only; parity is preserved by dropping here as well).
            return
        feed = Feed(symbol=symbol, cadence=interval)
        for adjustment in ("all", "raw"):
            key = self._store_key(feed, adjustment)
            self._ensure_cap(key)
            with self._lock_for(key):
                cap = self._cap_ring
                n_old = self._n.get(key, 0)
                head_old = self._head.get(key, 0)
                if n_old == cap:
                    self._head[key] = (head_old + 1) % cap
                    nrows = n_old
                else:
                    nrows = n_old + 1
                head = self._head.get(key, 0)
                write = (head + nrows - 1) % cap
                self._ts[key][write] = int(ts.value)
                cols = self._cols[key]
                cols["Open"][write] = cur["open"]
                cols["High"][write] = cur["high"]
                cols["Low"][write] = cur["low"]
                cols["Close"][write] = cur["close"]
                cols["Volume"][write] = cur["volume"]
                self._n[key] = nrows
            self._bump_cov(key, int(ts.value))
            self._extend_built(key, int(ts.value), cur, n_old, head_old)

    @staticmethod
    def _is_rth(ts: pd.Timestamp) -> bool:
        et = ts.tz_localize("UTC").tz_convert("America/New_York")
        return _RTH_START_MIN <= et.hour * 60 + et.minute < _RTH_END_MIN

    def _ensure_cap(self, key: tuple[str, str, str]) -> None:
        """Allocate the fixed-capacity ring arrays + per-key lock for *key* on
        first touch (writers only; a reader never reaches an unknown key)."""
        if key in self._ts:
            return
        cap = self._cap_ring
        self._ts[key] = np.empty(cap, dtype="datetime64[ns]")
        self._cols[key] = {c: np.empty(cap, dtype=np.float64) for c in BARS_COLUMNS}
        self._n[key] = 0
        self._head[key] = 0
        self._bar_locks.setdefault(key, threading.Lock())

    def _lock_for(self, key: tuple[str, str, str]) -> threading.Lock:
        """The per-key ring lock guarding row writes vs. snapshot copies.

        Created beside the ring arrays in ``_ensure_cap``; a reader only
        reaches a key whose arrays already exist, so the lock is present.
        """
        return self._bar_locks[key]

    def _bump_cov(self, key: tuple[str, str, str], ts_ns: int) -> None:
        """Advance the coverage envelope; on eviction the head stamp becomes the
        new envelope start."""
        cov = self._coverage.get(key, (None, None))
        if cov[0] is not None and cov[1] is not None and self._n[key] == self._cap_ring:
            head = self._head.get(key, 0)
            self._coverage[key] = (
                int(self._ts[key][head]) if self._n[key] > 0 else ts_ns,
                ts_ns,
            )
        else:
            self._coverage[key] = (
                ts_ns if cov[0] is None else min(cov[0], ts_ns),
                ts_ns,
            )
        if self.notify is not None:
            self.notify.set()

    def _from_frame(self, feed: Feed, merged: pd.DataFrame, adjustment: str) -> None:
        """Rebuild a feed's ring from an output-shaped DataFrame (naive UTC
        index; units normalised to ns for storage).  Long frames are capped to
        the most-recent ``cap`` rows so a seed wider than the ring still lands
        in a bounded store."""
        if merged is None or merged.empty:
            return
        key = self._store_key(feed, adjustment)
        self._built[key] = (0, 0, None)  # invalidate the read-side cache
        idx = pd.DatetimeIndex(merged.index)
        if idx.tz is not None:
            idx = idx.tz_convert("UTC").tz_localize(None)
        idx = idx[-self._cap_ring :]
        n = len(idx)
        self._ensure_cap(key)
        with self._lock_for(key):
            # Rebuild the ring atomically w.r.t. concurrent snapshot reads: the
            # index and every column land in the same lock hold.
            self._ts[key][:n] = idx.as_unit(
                "ns"
            ).asi8  # int64 ns regardless of frame unit
            cols = self._cols[key]
            for col in BARS_COLUMNS:
                cols[col][:n] = merged[col].to_numpy(dtype=np.float64)[
                    -self._cap_ring :
                ]
            self._head[key] = 0
            self._n[key] = n
        self._coverage[key] = (int(idx[0].value), int(idx[-1].value))
        if self.notify is not None:
            self.notify.set()

    def _empty(self) -> pd.DataFrame:
        return pd.DataFrame(
            {c: np.array([], dtype=np.float64) for c in BARS_COLUMNS}
            | {"symbol": np.array([], dtype=object)},
            index=pd.DatetimeIndex([], dtype="datetime64[us]"),
        )
