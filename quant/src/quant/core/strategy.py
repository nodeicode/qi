"""StrategyBase — the strategy primitive: one class owns the whole decision pipeline.

``StrategyBase`` replaces the engine-as-orchestrator model: the strategy IS the
pipeline. It exposes a data entry (:meth:`fetch`), a single author body
(:meth:`decide`), and an inherited :meth:`run` that consumes the published
frames, gates them by the venue's session calendar, drives the author body,
submits every returned ``Order`` to the venue's execution client, and appends
a deterministic decision record.

The delivery seam is a per-strategy pub/sub queue of :class:`Delivered` items:

* **live** — a driver calls :meth:`fetch` at the strategy's OWN cadence (bar
  alignment via ``closed_bar_asof``/``bar_close_utc`` is a choice ``fetch``
  makes, never a mandate); ``fetch`` publishes the settled frames the
  decisions need, and :meth:`run` drains them.
* **backtest** — the deterministic replay feeds the same queue seam
  synchronously (:meth:`publish` + :meth:`pump` / :meth:`run_sync`), so no
  event-loop interleaving can reorder frames; the queue's ``put_nowait`` /
  ``get_nowait`` path never touches a loop when no consumer is awaiting.

Construction validates the declarative surface: callable ``fetch`` and
``decide`` (naming what is missing), a ``BaseStrategyConfig`` instance, and a
registered venue id — a misdeclared strategy fails loudly at construction,
never silently at decision time.
"""

from __future__ import annotations

import asyncio
import logging
import time as _time
from collections.abc import AsyncIterable, AsyncIterator, Awaitable, Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, cast

import pandas as pd

from quant.data._shapes import Feed
from quant.observability import MonitorEmit, Span, SpanName
from quant.order import Order
from quant.portfolio import Portfolio
from quant.portfolio.base import Fill
from quant.portfolio.portfolio import _ReadOnlyPortfolio
from quant.utils.strategy_config import BaseStrategyConfig
from quant.utils.time import bar_close_utc, closed_bar_asof, is_daily_cadence
from quant.venue import registered_venues, venue_registered
from quant.venue.base import Venue, to_utc_naive

#: Per-strategy pub/sub queue cap: a producer that outpaces its consumer drops
#: the oldest published frame rather than growing without bound (a host that
#: delivers at a fixed cadence never approaches this; the cap is a backstop).
_QUEUE_CAP = 1 << 8


@dataclass(frozen=True)
class Delivered:
    """One settled frame published to a strategy's queue.

    ``feed`` is the feed identity the frame belongs to (its cadence drives the
    session gate), ``data`` is the settled data the author body reads, and
    ``now`` is the delivery instant (tz-naive UTC) — the deterministic time
    budget the run gates and records against. ``emit_ns`` is the producer's
    monotonic perf-counter stamp at publish time (``0`` when a host builds the
    frame directly and stamps nothing); it feeds the telemetry-only
    emit-to-process latency observation and never enters the decision record.
    """

    feed: Feed
    data: object
    now: pd.Timestamp
    emit_ns: int = 0


def _iso(value: datetime | pd.Timestamp) -> str:
    """Deterministic ISO string for the decision record (naive-UTC)."""
    return to_utc_naive(pd.Timestamp(value)).isoformat()


def _order_record(order: Order) -> dict[str, Any]:
    """Deterministic record of one typed order (no wall-clock timestamps)."""
    return {
        "kind": "order",
        "side": order.side.value,
        "qty": float(order.quantity),
        "symbol": order.instrument.symbol,
        "venue": order.venue,
        "price_type": order.price_type.value,
        "price": order.price,
        "tag": order.tag,
        "strategy": order.strategy,
    }


def _fill_record(fill: Fill | None) -> dict[str, Any] | None:
    """Deterministic record of one reported fill (``None`` for no fill)."""
    if fill is None:
        return None
    return {
        "venue": str(getattr(fill, "venue", "")),
        "symbol": str(getattr(fill, "symbol", "")),
        "side": str(getattr(fill, "side", "")).lower(),
        "qty": float(getattr(fill, "qty", 0) or 0),
        "price": float(getattr(fill, "price", 0) or 0),
        "strategy": str(getattr(fill, "strategy", "")),
    }


def _canonical_now(value: object) -> pd.Timestamp:
    """Coerce a delivery instant to the naive-UTC boundary convention.

    Accepts the structural ``now`` a strategy or host hands in (a pandas
    timestamp, an str, an int epoch, or anything else) and rejects nothing
    lazily — this helper is the single place aware time is normalized.
    """
    if isinstance(value, pd.Timestamp):
        return pd.Timestamp(to_utc_naive(value))
    if isinstance(value, (datetime, str, int)):
        return pd.Timestamp(to_utc_naive(pd.Timestamp(value)))
    return pd.Timestamp(to_utc_naive(pd.Timestamp(str(value))))


class StrategyBase:
    """One class owning the whole decision pipeline (fetch/decide/run).

    Subclasses declare ``config`` (a ``BaseStrategyConfig`` carrying the
    declarative ``instruments`` / ``feeds`` / ``venue`` plus risk/execution
    fields), implement :meth:`fetch` (data entry publisher) and :meth:`decide`
    (the author body returning typed ``Order`` s only), and inherit :meth:`run`
    plus the queue seam. Construction rejects a strategy missing ``fetch`` or
    ``decide``, a non-``BaseStrategyConfig`` config, or an unregistered venue
    id — each error names what is wrong.
    """

    #: Human-readable strategy name (registry key / log prefix).
    name: str = ""
    #: Strategy-owned config carrying risk/execution fields for the author.
    config: Any = None
    #: Declared typed instruments the strategy trades (config is authoritative,
    #: materialized into instance attributes at construction).
    instruments: list[Any]
    #: Declared bars feeds (config is authoritative; instance attrs).
    feeds: list[Any]
    #: Declared venue id the strategy's orders route to.
    venue: str = ""

    def __init__(
        self,
        config: BaseStrategyConfig | None = None,
        *,
        monitor_emit: MonitorEmit | None = None,
    ) -> None:
        # A subclass may set the config attribute before calling super() (the
        # loaders construct with no argument); an explicit argument wins.
        config = config if config is not None else getattr(self, "config", None)
        if not isinstance(config, BaseStrategyConfig):
            raise TypeError(
                f"Strategy {type(self).__name__!r} config must be a "
                "BaseStrategyConfig instance "
                f"(got {type(config).__name__ if config is not None else 'None'})"
            )
        self.config = config

        missing: list[str] = []
        if type(self).fetch is StrategyBase.fetch:
            missing.append("fetch(now, venue)")
        if type(self).decide is StrategyBase.decide:
            missing.append("decide(data, portfolio)")
        if missing:
            raise TypeError(
                f"Strategy {type(self).__name__!r} is missing "
                f"{', '.join(missing)} — implement the fetch/decide surface"
            )

        # Config is the source of truth for the declarative declarations; the
        # class attrs are the fallback for stubs and legacy test doubles.
        self.instruments = list(
            getattr(config, "instruments", None) or list(type(self).instruments)
        )
        self.feeds = list(getattr(config, "feeds", None) or list(type(self).feeds))
        # Config is the source of truth for the venue declaration; the class
        # attribute/default is the fallback so the config never loses to a
        # stale class-level default.
        venue = (
            getattr(config, "venue", None)
            or getattr(type(self), "venue", None)
            or getattr(self, "venue", "")
        )
        if venue and not venue_registered(venue):
            raise ValueError(
                f"Strategy {type(self).__name__!r} declares unknown venue "
                f"{venue!r}; registered venues: {registered_venues()}"
            )
        self.venue = venue or type(self).venue

        # ── delivery seam ─────────────────────────────────────────────────
        # Per-strategy pub/sub queue. ``put_nowait``/``get_nowait`` work
        # without a running event loop (used by the synchronous backtest
        # pump); ``await get()`` is the live consumer wake-up.
        self._queue: asyncio.Queue = asyncio.Queue(maxsize=_QUEUE_CAP)
        # Per-feed closed-bar cursor (bar-aligned fetch deduplication).
        self._delivered_open: dict[tuple, pd.Timestamp] = {}
        # Deterministic decision record of the run (replaces the engine
        # transcript as the replay/golden artifact).
        self._records: list[dict[str, Any]] = []
        self._monitor_emit = monitor_emit
        # Accumulator for the telemetry-only emit-to-process latency samples;
        # drained into one aggregate observation at the end of each run cycle
        # and never into the decision record.
        self._emit_process_samples: list[int] = []
        self._log = logging.getLogger(
            f"{__name__}.{getattr(self, 'name', None) or type(self).__name__}"
        )

    # ── records ──────────────────────────────────────────────────────────
    @property
    def records(self) -> list[dict[str, Any]]:
        """The deterministic decision record: one entry per dispatched frame."""
        return list(self._records)

    # ── author surface ───────────────────────────────────────────────────
    def fetch(self, now: object, venue: Venue) -> None:
        """Data entry: publish the settled frames decisions need for *now*.

        Called at the strategy's OWN cadence (live driver) or by ``run`` for
        each of its delivery stamps. A bar-aligned strategy publishes the
        closed window of its declared feeds via :meth:`publish` when
        :func:`quant.utils.time.closed_bar_asof` advanced past its cursor;
        an empty publish means not due and is a no-op. Must be overridden.
        """
        raise NotImplementedError(
            f"Strategy {type(self).__name__!r} must implement fetch(now, venue)"
        )

    def decide(self, data: object, portfolio: object) -> list[Order]:
        """Author body: generate entries and evaluate positions for exits.

        ``data`` is one published frame (adjusted bars only); ``portfolio`` is
        the injected read-only portfolio holding this strategy's open
        positions. Returns typed ``Order`` s built through ``make_order``; an
        exit/reduce is an opposite-side ``Order`` sized by the author from the
        open position (empty = do nothing). Must be overridden.
        """
        raise NotImplementedError(
            f"Strategy {type(self).__name__!r} must implement decide(data, portfolio)"
        )

    # ── publishing / queue seam ───────────────────────────────────────────
    def publish(self, feed: Feed, data: object, *, now: object) -> None:
        """Publish one settled frame for *feed* into the delivery queue.

        *now* is the delivery instant (naive-UTC); the session gate and the
        decision record use it. The queue is per-strategy, so concurrent
        producers (the live cadence driver, streams) fan in order. Each
        published frame is stamped with the current perf-counter instant so
        its emit-to-process wait can be observed (telemetry-only).

        When a producer outpaces its consumer and the queue is already at its
        cap, the oldest queued frame is dropped (``get_nowait``) to make room
        for the newest — never raised — so the most recent market state always
        wins and a slow consumer never stalls or loses all fresh frames.
        """
        try:
            self._queue.put_nowait(
                Delivered(
                    feed,
                    data,
                    _canonical_now(now),
                    emit_ns=_time.perf_counter_ns(),
                )
            )
        except asyncio.QueueFull:
            # Drop the oldest queued frame, then publish the new one.
            self._queue.get_nowait()
            self._queue.put_nowait(
                Delivered(
                    feed,
                    data,
                    _canonical_now(now),
                    emit_ns=_time.perf_counter_ns(),
                )
            )

    def next_closed(self, feed: Feed, now: object) -> pd.Timestamp | None:
        """The newest closed bar-open for *feed* as of *now* not yet published.

        Pure boundary computation: returns the ``closed_bar_asof(now,
        cadence)`` boundary while it lies past the stored cursor (a fresh
        bar) and ``None`` afterwards (not due). The cursor is NOT advanced
        here — a bar-aligned ``fetch`` records the delivery with
        :meth:`advance_closed` only after a successful :meth:`publish`, so a
        failed data read re-offers the same boundary on the next call. The
        cursor is per feed key, so each declared cadence advances
        independently.
        """
        closed = closed_bar_asof(now, feed.cadence)
        key = feed.key()
        last = self._delivered_open.get(key)
        if last is not None and closed <= last:
            return None
        return closed

    def advance_closed(self, feed: Feed, boundary: pd.Timestamp) -> None:
        """Record *boundary* as the newest published closed bar-open for *feed*.

        A bar-aligned ``fetch`` calls this immediately after a successful
        :meth:`publish` so the cursor stores only what was actually
        delivered: a read that never published (no data source, a raising
        read) leaves the boundary unrecorded and :meth:`next_closed` re-offers
        it on the next call.
        """
        self._delivered_open[feed.key()] = boundary

    # ── warm start (off the decision path) ───────────────────────────────
    def backfill(self, venue: Venue, *, now: object | None = None) -> bool:
        """Pre-warm the declared feeds' store off the decision path.

        For each declared feed, reads the closed lookback window through the
        venue's data source (``get_data(feed, start, end)``) so the first live
        ``fetch`` after market open serves from the backfilled store instead
        of running cold. A non-empty warm read is also pushed into the venue's
        live in-memory bar store via ``seed_mem_bars`` (when the data source
        exposes one) so that store, not just the read path, starts warm.
        Best-effort: a missing data source, a failed read, or a failed seed
        leaves the first run cold. Emits a ``WARMUP_TOTAL`` span (when a hook
        is wired) and returns True if any feed's read succeeded. The per-feed
        closed-bar cursor is deliberately NOT advanced here, so the first due
        ``fetch`` still publishes its window fresh.
        """
        data_source = getattr(venue, "data_source", None)
        get_data = getattr(data_source, "get_data", None)
        if get_data is None:
            return False
        now_ts = _canonical_now(now) if now is not None else _utcnow()
        lookback = int(getattr(self.config, "BARS_LOOKBACK_DAYS", 120))
        event: dict[str, Any] = {"kind": "warmup", "warmed": False}
        with Span(SpanName.WARMUP_TOTAL, emit=self._monitor_emit, event=event):
            warmed = False
            for feed in self.feeds:
                end = closed_bar_asof(now_ts, feed.cadence)
                start = end - pd.Timedelta(days=lookback)
                try:
                    frame = get_data(feed, start, end)
                    warmed = True
                    if frame is not None and not getattr(frame, "empty", True):
                        # Seed the live in-memory store off the warm read so
                        # the store's fast path serves the same window; the
                        # REST frame is authoritative through its last close.
                        seed_mem_bars = getattr(data_source, "seed_mem_bars", None)
                        if callable(seed_mem_bars):
                            seed_mem_bars(
                                feed,
                                frame,
                                seed_end=bar_close_utc(end, feed.cadence),
                            )
                except Exception:
                    # Best-effort: a failed warm read or seed leaves the first
                    # run cold.
                    self._log.exception("backfill failed for %s", feed.key())
            event["warmed"] = warmed
        return warmed

    # ── run: the whole pipeline ────────────────────────────────────────────
    async def run(
        self,
        venue: Venue,
        source: Iterable[object] | AsyncIterable[object] | None = None,
    ) -> list[dict[str, Any]]:
        """Own the whole pipeline for one due run: fetch → decide → submit.

        With *source* (an async iterable of delivery stamps), each stamp
        triggers the strategy's :meth:`fetch` (which publishes the settled
        frames into the queue) and then drains the published frames: for each
        session-allowed frame the author body runs, the returned ``Order`` s
        are submitted to ``venue.execution_client``, and the decision record
        is appended. Without *source* one due run happens at the current
        instant. In live a driver supplies the cadence stamps; in backtest the
        host publishes frames directly and uses :meth:`pump` (never real
        event-loop scheduling). Returns the records of this run.

        A raising ``fetch`` is contained: it is logged as a ``fetch_error``
        span (when a monitor hook is wired) and its stamp skipped, so a live
        loop survives a bad data read and keeps processing later stamps.
        """
        records: list[dict[str, Any]] = []
        stamps = source if source is not None else (_utcnow(),)
        async for stamp in _aiter_stamps(stamps):
            now = _canonical_now(stamp)
            fetch_event: dict[str, Any] = {
                "kind": "fetch",
                "strategy": self._log.name,
            }
            with Span(
                SpanName.FETCH,
                emit=self._monitor_emit,
                event=fetch_event,
            ):
                try:
                    produced = self.fetch(now, venue)
                    if isinstance(produced, Awaitable):
                        await produced
                except Exception:
                    # A data-entry failure is contained: report the span as a
                    # fetch_error, log it, and move on to the next stamp so a
                    # live loop survives a bad fetch.
                    fetch_event["kind"] = "fetch_error"
                    self._log.exception(
                        "fetch failed at %s; continuing to next stamp", now
                    )
            records.extend(self.pump(venue))
        return records

    def pump(self, venue: Venue) -> list[dict[str, Any]]:
        """Drain every currently-published frame synchronously (backtest seam).

        The deterministic replay feeds frames via :meth:`publish` and calls
        this inside the same task — no yield, no event-loop interleaving, so
        backtest frame order is exactly the published order. ``run`` drains
        via this same seam, so each due run also emits one aggregate
        emit-to-process latency observation at the end of the drain (skipped
        with no stamped frames or no monitor hook; telemetry-only). Returns
        the records of the drained frames.
        """
        records: list[dict[str, Any]] = []
        while True:
            try:
                item = self._queue.get_nowait()
            except asyncio.QueueEmpty:
                break
            record = self._process(item, venue)
            if record is not None:
                records.append(record)
        self._emit_process_latency()
        return records

    def run_sync(
        self, venue: Venue, frames: Iterable[Delivered]
    ) -> list[dict[str, Any]]:
        """Process an explicit ``Delivered`` frame sequence synchronously.

        Equivalent to publishing + pumping for each frame in order; provided
        for hosts (e.g. the backtester) that build the frame sequence
        themselves. Gated frames produce no record. Emits one aggregate
        emit-to-process latency observation after the batch (when stamped
        frames were processed and a monitor hook is wired; telemetry-only).
        """
        records: list[dict[str, Any]] = []
        for item in frames:
            record = self._process(item, venue)
            if record is not None:
                records.append(record)
        self._emit_process_latency()
        return records

    def run_tick(
        self, feed: Feed, data: object, *, now: object, venue: Venue
    ) -> dict[str, Any] | None:
        """Process one published frame in isolation; returns its record.

        The frame is stamped with the current perf-counter instant as its
        emit-to-process latency seed and one aggregate observation is emitted
        afterwards (skip when no monitor hook; never into the record).
        """
        record = self._process(
            Delivered(
                feed,
                data,
                _canonical_now(now),
                emit_ns=_time.perf_counter_ns(),
            ),
            venue,
        )
        self._emit_process_latency()
        return record

    # ── internals ─────────────────────────────────────────────────────────
    def _record_wake_latency(self, item: Delivered) -> None:
        """Accumulate one emit-to-process latency sample for *item*.

        The sample is the monotonic elapsed time between the producer's
        ``emit_ns`` stamp and this dispatch, later capped into a per-run
        aggregate observation. Only a stamped frame (``emit_ns > 0``)
        contributes; a host-built frame without a stamp is skipped. With no
        monitor hook wired the read is skipped entirely so a telemetry-free
        run pays nothing extra.
        """
        if self._monitor_emit is None or item.emit_ns <= 0:
            return
        self._emit_process_samples.append(_time.perf_counter_ns() - item.emit_ns)

    def _emit_process_latency(self) -> None:
        """Emit ONE aggregate emit-to-process latency observation this cycle.

        Caps the samples drained since the last emission with ``min`` / ``p50``
        / ``p95`` / ``max`` in milliseconds (monotonic:
        ``min <= p50 <= p95 <= max``). Skips entirely when no stamped frame
        was processed or no monitor hook is wired. The accumulator is always
        drained so ``pump`` / ``run_sync`` / ``run_tick`` emit at most one
        observation each; the payload is telemetry-only and never enters the
        decision record.
        """
        samples = sorted(self._emit_process_samples)
        self._emit_process_samples = []
        if not samples or self._monitor_emit is None:
            return

        def _pct(p: float) -> float:
            # Linear interpolation of the percentile rank over the sorted
            # samples (a single sample yields its own value for every pct).
            rank = p * (len(samples) - 1)
            lo = int(rank)
            hi = min(lo + 1, len(samples) - 1)
            return samples[lo] * (1 - (rank - lo)) + samples[hi] * (rank - lo)

        self._monitor_emit(
            {
                "kind": "emit_to_process",
                "strategy": self._log.name,
                "min_ms": round(samples[0] / 1_000_000, 6),
                "p50_ms": round(_pct(0.50) / 1_000_000, 6),
                "p95_ms": round(_pct(0.95) / 1_000_000, 6),
                "max_ms": round(samples[-1] / 1_000_000, 6),
            }
        )

    def _process(self, item: Delivered, venue: Venue) -> dict[str, Any] | None:
        """One deterministic dispatch unit: gate → decide → submit → record.

        The frame's feed cadence decides the gate: a daily-or-longer bar
        represents its whole trading session and runs even when the venue is
        currently closed; an intraday frame only dispatches while
        ``venue.is_open_at(now)``. A gated frame produces no record (nothing
        ran). The account injected to the author body is sourced from the venue
        (its simulation ledger live / reconstructed account), never passed in.
        """
        feed, data, now = item.feed, item.data, item.now
        if not self._session_allows(feed, now, venue):
            self._log.debug("skipping %s frame at %s: venue session closed", feed, now)
            return None
        self._record_wake_latency(item)

        portfolio = self._portfolio_view(now, venue)
        with Span(
            SpanName.DECIDE,
            emit=self._monitor_emit,
            event={"kind": "decide", "strategy": self._log.name},
        ):
            try:
                decisions = list(self.decide(data, portfolio) or [])
            except Exception:
                # A strategy bug fails this dispatch loudly and is contained:
                # it never mutates the venue or portfolio, so later frames run.
                self._log.exception("decide failed at %s for feed %s", now, feed)
                decisions = []

        fills: list[Fill | None] = []
        for order in decisions:
            if not isinstance(order, Order):
                # A non-Order decision item is a misdeclaration on the typed
                # seam: reject it for this tick (logged, never submitted).
                self._log.error(
                    "strategy returned non-Order decision %r — not submitted", order
                )
                fills.append(None)
                continue
            with Span(
                SpanName.DECISION_SUBMIT,
                emit=self._monitor_emit,
                event={"kind": "submit", "strategy": self._log.name},
            ):
                fills.append(self._submit(venue, order, now=now, cadence=feed.cadence))

        record: dict[str, Any] = {
            "now": _iso(now),
            "feed": list(feed.key()),
            "decisions": [_order_record(o) for o in decisions if isinstance(o, Order)],
            "fills": [None if f is None else _fill_record(f) for f in fills],
        }
        self._records.append(record)
        return record

    def _session_allows(self, feed: Feed, now: object, venue: Venue) -> bool:
        """The pinned venue-session gate: never strategy-replaceable.

        Daily-or-longer bars run regardless of the wall-clock session (they
        represent a whole trading session); intraday frames are gated by
        ``venue.is_open_at(now)``. A venue without a session answer allows
        the dispatch (its data delivery is authoritative).
        """
        if is_daily_cadence(feed.cadence):
            return True
        is_open = getattr(venue, "is_open_at", None)
        if callable(is_open):
            return bool(is_open(now))
        return True

    def _portfolio_view(self, now: object, venue: Venue) -> _ReadOnlyPortfolio:
        """The author-body account, sourced from the venue (never a host input).

        ``venue.reconstruct_portfolio(now)`` is the venue's account seam (the
        backtest ledger / a live reconstructed account); a venue without
        account access surfaces a synthetic portfolio at the config's starting
        equity. The injected object is always a constructed read-only view.
        """
        reconstruct = getattr(venue, "reconstruct_portfolio", None)
        if callable(reconstruct):
            try:
                account = reconstruct(now=_canonical_now(now))
            except Exception:
                account = None
        else:
            account = getattr(venue, "portfolio", None)
        if account is None:
            starting = float(getattr(self.config, "INITIAL_CAPITAL", 100_000.0))
            account = Portfolio(starting_equity=starting)
        return account.read_only()

    def _submit(
        self,
        venue: Venue,
        order: Order,
        *,
        now: object | None = None,
        cadence: str | None = None,
    ) -> Fill | None:
        """Submit one typed order to the venue's execution client.

        ``now`` (the delivery instant) and ``cadence`` (the frame's cadence)
        are forwarded so the venue can clock/pric a fill in tradable space
        (backtest) or route the order under live session gates — the fill clock
        is venue-owned, never derived here. The venue is the final
        order-execution authority; a venue without a client reports ``None``
        (the order is logged as unsubmitted, never
        silently swallowed into the record as a fill).
        """
        client = getattr(venue, "execution_client", None)
        submit = getattr(client, "submit", None)
        if submit is None:
            self._log.warning(
                "venue %s has no execution client; order %s not submitted",
                getattr(venue, "id", venue),
                _order_record(order),
            )
            return None
        return submit(
            order,
            now=_canonical_now(now) if now is not None else None,
            cadence=cadence,
        )


def _utcnow() -> pd.Timestamp:
    """The current instant as a naive-UTC stamp (default one-shot due run)."""
    return pd.Timestamp(datetime.now(UTC))


async def _aiter_stamps(
    stamps: Iterable[object] | AsyncIterable[object],
) -> AsyncIterator[object]:
    """Yield *stamps* asynchronously whether it is an async or sync iterable.

    A sync iterable (e.g. a test's scripted stamp list, or the one-shot
    default) is wrapped so ``run`` has one consumption shape; an async
    iterable (a live cadence stream) is passed through.
    """
    if hasattr(stamps, "__aiter__"):
        async for stamp in cast("AsyncIterable[object]", stamps):
            yield stamp
    else:
        for stamp in stamps:
            yield stamp
