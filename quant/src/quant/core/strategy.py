"""StrategyBase — the strategy primitive: one class drives the whole decision loop.

``StrategyBase`` replaces the engine-as-orchestrator model: the strategy IS the
pipeline. It exposes a data entry ``fetch`` (an async generator the strategy
writes — it awaits the feed of the handler that was injected, and yields one
``Delivered`` frame per decision), a single author body ``decide``, and a thin
inherited ``run`` that consumes ``fetch`` and dispatches: session gate →
author body → submit typed ``Order`` s to the venue → append a deterministic
decision record — and stream that record to the monitor the instant it is
generated (a no-op without an emit hook).

The delivery model is producer-driven, owned by the data side:

* **Producer side** — ``self.data`` (the handler the host injected) owns the
  series and its timing: it feeds settled ``(frame, stamp)`` decision items to
  a consumer and serves research windows on request. Backtest replays the same
  served sequence deterministically. There is no clock on the consumer path.
* **Consumer side** — ``fetch`` is an async generator that awaits the source's
  feed and yields frames. The strategy never polls and never reads a clock; it
  reacts. Ending a pass belongs to the run: it races the awaited next frame
  against the caller's stop event, so a feed blocked on a bar that never comes
  returns as soon as the caller stops.

A strategy owns its data source; the venue never does. The host injects it —
the trader a broker-backed live handler, the backtester a replay handler over
the run window — and ``fetch`` calls that handler directly (``feed`` for
settled decision frames, ``get_data`` for a research window). There is
**no shared data interface**: the handler is concrete, the strategy is free to
call whatever it offers, and ``self.data`` is typed as ``Any`` on purpose —
the strategy and its host agree on a handler, not on a protocol. A strategy
that reads nothing is legal (``self.data`` may be ``None``); one that reads
must fail loudly itself, because the pipeline cannot guess what it wanted.

Construction validates the declarative surface: callable ``fetch`` and
``decide`` (naming what is missing), a ``BaseStrategyConfig`` instance, and a
registered venue id.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import AsyncIterator
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pandas as pd

from quant.observability import MonitorEmit, Span, SpanName
from quant.order import Order
from quant.portfolio import Portfolio
from quant.portfolio.base import Fill
from quant.portfolio.portfolio import _ReadOnlyPortfolio
from quant.utils.strategy_config import BaseStrategyConfig
from quant.utils.time import is_daily_cadence
from quant.venue import registered_venues, venue_registered
from quant.venue.base import Venue, to_utc_naive


@dataclass(frozen=True)
class Delivered:
    """One frame the strategy's ``fetch`` yielded for a decision.

    ``data`` is what the author body reads (a window, a quote snapshot, a
    series point, …); ``now`` is the delivery instant (tz-naive UTC) the run
    gates and records against; ``cadence`` is the bar cadence the frame
    belongs to when the strategy subscribes bar channels (used for the
    venue-session gate and the fill clock — a plain per-subscribe string, not
    a feed identity, ``None`` for non-bar frames). Minimal by design — no
    feed object, no emit stamp; it is the strategy's payload plus a time and
    cadence budget.
    """

    data: object
    now: pd.Timestamp
    cadence: str | None = None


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
    """Coerce a delivery instant to the naive-UTC boundary convention."""
    if isinstance(value, pd.Timestamp):
        return pd.Timestamp(to_utc_naive(value))
    if isinstance(value, (datetime, str, int)):
        return pd.Timestamp(to_utc_naive(pd.Timestamp(value)))
    return pd.Timestamp(to_utc_naive(pd.Timestamp(str(value))))


class _StopWatch:
    """Bridge a caller's ``threading.Event`` into one run's event loop.

    A run awaits its strategy's feed, and a live feed can block indefinitely on
    a bar that never settles; a stop raised on another thread must reach that
    await. The bridge is one daemon thread per run: it blocks on the event and
    schedules a single loop callback that sets an ``asyncio.Event``. Nothing
    polls and nothing sleeps — not per frame and not per run — and the thread
    exits as soon as the event is set. A run that finishes first closes the
    loop-side wait, so its loop leaves no pending task behind; a later stop of
    the caller's event then finds a closed loop and simply drops its callback.
    """

    def __init__(self, stop: threading.Event) -> None:
        self._loop = asyncio.get_running_loop()
        self._stop = stop
        self._reached = asyncio.Event()
        self._waiter: asyncio.Future[Any] | None = None
        if stop.is_set():
            self._reached.set()
        else:
            threading.Thread(
                target=self._watch, name="strategy-run-stop", daemon=True
            ).start()

    def _watch(self) -> None:
        self._stop.wait()
        try:
            self._loop.call_soon_threadsafe(self._reached.set)
        except RuntimeError:
            # The run already ended and its loop closed; no one is listening.
            return

    @property
    def reached(self) -> asyncio.Future[Any]:
        """The loop-side wait a run races its next frame against (made once)."""
        if self._waiter is None:
            self._waiter = asyncio.ensure_future(self._reached.wait())
        return self._waiter

    async def halted(self, frame_wait: asyncio.Future[Any]) -> bool:
        """True when the stop won the race; ends the losing frame await."""
        awaiting: set[asyncio.Future[Any]] = {frame_wait, self.reached}
        await asyncio.wait(awaiting, return_when=asyncio.FIRST_COMPLETED)
        if self._reached.is_set():
            if frame_wait.done():
                # The frame wait already finished; consume its outcome so a
                # raise it carried is never reported as an unretrieved task
                # exception when it is collected.
                frame_wait.exception()
            else:
                # Cancel and await the pending ``__anext__`` so the handler's
                # own ``finally`` (dropping its subscription) runs before the
                # run ends.
                frame_wait.cancel()
                with suppress(asyncio.CancelledError):
                    await frame_wait
            return True
        return False

    async def close(self) -> None:
        """Drop the loop-side wait so the loop ends with nothing pending."""
        if self._waiter is None:
            return
        self._waiter.cancel()
        with suppress(asyncio.CancelledError):
            await self._waiter


class StrategyBase:
    """One class owning the whole decision pipeline.

    Subclasses carry a ``config`` (a ``BaseStrategyConfig`` with declarative
    ``instruments`` / ``venue`` plus risk/execution fields), implement
    :meth:`fetch` (the event-driven data entry, an async generator) and
    :meth:`decide` (the author body returning typed ``Order`` s only), and
    inherit :meth:`run` plus the dispatch record. Construction rejects a
    strategy missing ``fetch`` or ``decide``, a non-``BaseStrategyConfig``
    config, or an unregistered venue id — each error names what is wrong.
    """

    #: Human-readable strategy name (registry key / log prefix).
    name: str = ""
    #: Strategy-owned config carrying risk/execution fields for the author.
    config: Any = None
    #: Declared typed instruments the strategy trades (from config).
    instruments: list[Any]
    #: Declared venue id the strategy's orders route to.
    venue: str = ""
    #: The environment's data source, injected by the host that runs the
    #: strategy: the trader attaches a broker-backed live handler, the
    #: backtester a replay handler over the run window. Typed ``Any`` because
    #: there is no shared data interface — each handler is concrete, and the
    #: strategy calls the handler it expects. ``None`` is legal — a strategy
    #: may read nothing at all — so a strategy that does read is responsible
    #: for raising a clear error when it finds no source.
    data: Any = None

    def __init__(
        self,
        config: BaseStrategyConfig | None = None,
        *,
        data: object = None,
        monitor_emit: MonitorEmit | None = None,
    ) -> None:
        config = config if config is not None else getattr(self, "config", None)
        if not isinstance(config, BaseStrategyConfig):
            raise TypeError(
                f"Strategy {type(self).__name__!r} config must be a "
                "BaseStrategyConfig instance "
                f"(got {type(config).__name__ if config is not None else 'None'})"
            )
        self.config = config
        self.data = data

        missing: list[str] = []
        if type(self).fetch is StrategyBase.fetch:
            missing.append("fetch(venue)")
        if type(self).decide is StrategyBase.decide:
            missing.append("decide(data, portfolio)")
        if missing:
            raise TypeError(
                f"Strategy {type(self).__name__!r} is missing "
                f"{', '.join(missing)} — implement the fetch/decide surface"
            )

        self.instruments = list(getattr(config, "instruments", None) or [])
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

        self._records: list[dict[str, Any]] = []
        self._monitor_emit = monitor_emit
        self._log = logging.getLogger(
            f"{__name__}.{getattr(self, 'name', None) or type(self).__name__}"
        )

    # ── records ──────────────────────────────────────────────────────────
    @property
    def records(self) -> list[dict[str, Any]]:
        """The deterministic decision record: one entry per dispatched frame."""
        return list(self._records)

    # ── author surface ────────────────────────────────────────────────────
    async def fetch(
        self,
        venue: Venue,
        *,
        stop: threading.Event | None = None,
        run_start: pd.Timestamp | None = None,
    ) -> AsyncIterator[Delivered]:
        """Data entry: await the handler's feed and yield decision frames.

        The strategy's async generator. It awaits the feed of its own injected
        handler (``feed(...)``, which yields ``(frame, stamp)`` per settled bar)
        and yields one ``Delivered`` frame per decision at whatever cadence and
        schedule the strategy chooses — explicitly NOT bar-driven unless the
        strategy opts in. It owns no state and reads no clock: it reacts to the
        handler's delivery and never polls. A raising body aborts the run
        (there is no per-frame containment above the loop); ending a pass while
        it is blocked belongs to the run, which cancels this generator and lets
        the handler's ``finally`` clean up. Must be overridden; the base yields
        nothing and construction rejects a subclass that leaves it
        unimplemented.
        """
        for _ in ():
            yield  # pragma: no cover - marks the base as an async generator
        raise NotImplementedError(
            f"Strategy {type(self).__name__!r} must implement fetch(venue)"
        )

    def decide(self, data: object, portfolio: object) -> list[Order]:
        """Author body: generate entries and evaluate positions for exits.

        ``data`` is one delivered frame; ``portfolio`` is the injected
        read-only portfolio holding this strategy's open positions. Returns
        typed ``Order`` s built through ``make_order``; an exit/reduce is an
        opposite-side ``Order`` sized by the author from the open position
        (empty = do nothing). Must be overridden.
        """
        raise NotImplementedError(
            f"Strategy {type(self).__name__!r} must implement decide(data, portfolio)"
        )

    # ── run: the whole pipeline ───────────────────────────────────────────
    async def run(
        self,
        venue: Venue,
        *,
        stop: threading.Event | None = None,
        run_start: pd.Timestamp | None = None,
    ) -> list[dict[str, Any]]:
        """Drive the strategy's own ``fetch`` and dispatch each frame.

        Consumes ``fetch`` serially — one ``Delivered`` frame per decision:
        session gate, author body, venue submission, record — and each record
        is streamed to the monitor the instant it is generated (hook absent →
        no-op, so determinism suites see nothing). ``run_start`` is
        the earliest delivery instant the run considers (a backtest bounds its
        timeline at the run start; live leaves it ``None`` for full lookback).

        Cancellation belongs to the run, not to ``fetch``: with a ``stop``
        event, each awaited next frame is raced against it, so a feed blocked
        on a bar that never settles ends as soon as the caller stops. The stop
        wins by cancelling the pending frame await, then closing the generator
        — its ``finally`` runs, no task is left pending, and the run returns
        the records collected so far. Without ``stop`` the frames are awaited
        plainly; an exhausted source ends the run normally either way.
        Returns the records of this run.
        """
        records: list[dict[str, Any]] = []
        # The generator is closed explicitly: an author's ``finally``/``async
        # with`` cleanup must run when the run ends (including on the exception
        # path), not whenever the surrounding event loop happens to shut down.
        stream = self.fetch(venue, stop=stop, run_start=run_start)
        stop_watch = _StopWatch(stop) if stop is not None else None
        try:
            if stop_watch is None:
                async for delivered in stream:
                    record = self._dispatch(delivered, venue)
                    if record is not None:
                        records.append(record)
            else:
                while True:
                    frame_wait = asyncio.ensure_future(stream.__anext__())
                    if await stop_watch.halted(frame_wait):
                        break
                    try:
                        delivered = frame_wait.result()
                    except StopAsyncIteration:
                        break
                    record = self._dispatch(delivered, venue)
                    if record is not None:
                        records.append(record)
        finally:
            if stop_watch is not None:
                await stop_watch.close()
            # Not every async iterator exposes ``aclose``; close it when it does
            # so an author's cleanup runs at run end rather than at loop
            # shutdown.
            aclose = getattr(stream, "aclose", None)
            if aclose is not None:
                await aclose()
        return records

    # ── internals ─────────────────────────────────────────────────────────
    def _dispatch(self, delivered: Delivered, venue: Venue) -> dict[str, Any] | None:
        """One deterministic dispatch unit: gate → decide → submit → record.

        The account injected to the author body is sourced from the venue (its
        simulation ledger live / reconstructed account), never passed in. A
        raise in ``decide`` fails this dispatch loudly and is contained
        (later frames continue). The record carries no feed identity.
        """
        now = _canonical_now(delivered.now)
        if not self._session_allows(delivered, now, venue):
            self._log.debug(
                "skipping frame at %s (cadence %s): venue session closed",
                now,
                delivered.cadence,
            )
            return None
        portfolio = self._portfolio_view(now, venue)
        with Span(
            SpanName.DECIDE,
            emit=self._monitor_emit,
            event={"kind": "decide", "strategy": self._log.name},
        ):
            try:
                decisions = list(self.decide(delivered.data, portfolio) or [])
            except Exception:
                # A strategy bug fails this dispatch loudly and is contained:
                # it never mutates the venue or portfolio, so later frames run.
                self._log.exception("decide failed at %s", now)
                decisions = []

        fills: list[Fill | None] = []
        for order in decisions:
            if not isinstance(order, Order):
                self._log.error(
                    "strategy returned non-Order decision %r — not submitted", order
                )
                continue
            # One venue submission failing must not lose the frame: it is
            # contained per order (like ``decide``), so earlier fills keep their
            # record and later frames still dispatch. A live execution client
            # raises on ordinary broker conditions (no client, no fill report,
            # unpriceable fill), so this fence is load-bearing.
            try:
                fill = self._submit(venue, order, now=now, cadence=delivered.cadence)
            except Exception:
                self._log.exception(
                    "venue submission failed for %s at %s",
                    _order_record(order),
                    now,
                )
                fill = None
            fills.append(fill)
            if fill is not None:
                fill_record = _fill_record(fill)
                if fill_record is not None:
                    self._emit_fill(fill_record, now)

        record: dict[str, Any] = {
            "now": _iso(now),
            "decisions": [_order_record(o) for o in decisions if isinstance(o, Order)],
            # One fill slot per submitted order, so ``decisions`` and ``fills``
            # stay index-aligned (a non-Order return is logged and not recorded).
            "fills": [None if f is None else _fill_record(f) for f in fills],
        }
        self._records.append(record)
        self._emit_record(record)
        return record

    def _emit_record(self, record: dict[str, Any]) -> None:
        """Stream one decision record to the monitor the instant it is made.

        The emitted event carries the deterministic record verbatim plus the
        wall-clock observed-at stamp and the strategy tag — both on the event
        only, never on the record, so goldens/replays see no wall clock. An
        absent emit hook (backtest) is a no-op at zero cost.
        """
        if self._monitor_emit is None:
            return
        self._monitor_emit(
            {
                "kind": "decision",
                "strategy": self._log.name,
                "ts": datetime.now(UTC).isoformat(),
                **record,
            }
        )

    def _emit_fill(self, fill_record: dict[str, Any], now: pd.Timestamp) -> None:
        """Stream one venue-reported fill to the monitor the instant it lands.

        A fill is rarer than a frame, so this per-fill event adds no work to
        the per-frame path; it carries the deterministic fill record plus the
        delivery instant and a wall-clock stamp (event only, never on a
        record). Routed to the OpenTelemetry logs lane by ``kind``. The record
        is built once by the caller and reused here (no second conversion).
        """
        if self._monitor_emit is None:
            return
        self._monitor_emit(
            {
                # Framing keys land LAST so the fill row's own ``strategy``
                # (stamped on the Fill by the venue client) can never overwrite
                # the event's filtering tag — this row filters with the same
                # logger-name tag as decision rows.
                **fill_record,
                "kind": "fill",
                "strategy": self._log.name,
                "now": _iso(now),
                "ts": datetime.now(UTC).isoformat(),
            }
        )

    def _session_allows(self, delivered: Delivered, now: object, venue: Venue) -> bool:
        """Venue-session gate (never strategy-replaceable). Daily-or-longer
        cadences represent a whole trading session and run regardless of the
        wall-clock state; intraday frames are gated by ``venue.is_open_at``.
        A frame with no cadence (non-bar) is allowed — its producer decided
        the timing. A venue without a session answer allows the dispatch.
        """
        if delivered.cadence is None or is_daily_cadence(delivered.cadence):
            return True
        is_open = getattr(venue, "is_open_at", None)
        if callable(is_open):
            return bool(is_open(now))
        return True

    def _portfolio_view(self, now: object, venue: Venue) -> _ReadOnlyPortfolio:
        """The author-body account, sourced from the venue (never a host input).

        A failed account read must not silently look like an empty account: an
        author body that sees zero positions would skip its exits and its
        concurrent-position gate, submitting duplicate entries against real
        holdings. The failure is logged loudly and the venue's last known
        account is preferred; a synthetic portfolio is the explicitly logged
        last resort (venue-less stubs, a first boot with no account attached).
        """
        reconstruct = getattr(venue, "reconstruct_portfolio", None)
        if callable(reconstruct):
            try:
                account = reconstruct(now=_canonical_now(now))
            except Exception:
                self._log.exception(
                    "venue %s account read failed at %s; using last known portfolio",
                    getattr(venue, "id", venue),
                    now,
                )
                account = getattr(venue, "portfolio", None)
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

        ``now`` and ``cadence`` are forwarded so the venue can clock/pric a
        fill in tradable space — the fill clock is venue-owned. The venue is
        the final order-execution authority; a venue without a client reports
        ``None`` (logged, never silently recorded as a fill).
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
        # An order built on another venue's instrument must not be silently
        # filled by this venue's client: the venue is the execution authority.
        # Compared against the strategy's declared venue (the id the author
        # routed to) rather than the venue object's id, so a test double or a
        # shared venue wrapper cannot trip a false positive.
        order_venue = getattr(order, "venue", None)
        declared = getattr(self, "venue", "") or getattr(venue, "id", None)
        if order_venue and declared and order_venue != declared:
            self._log.error(
                "order for venue %r submitted on venue %r — not submitted",
                order_venue,
                declared,
            )
            return None
        with Span(
            SpanName.DECISION_SUBMIT,
            emit=self._monitor_emit,
            event={"kind": "decision_submit", "strategy": self._log.name},
        ):
            return submit(
                order,
                now=_canonical_now(now) if now is not None else None,
                cadence=cadence,
            )
