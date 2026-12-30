"""StrategyBase — the strategy primitive: one class drives the whole decision loop.

``StrategyBase`` replaces the engine-as-orchestrator model: the strategy IS the
pipeline. It exposes a data entry ``fetch`` (an async generator the strategy
writes — it reads the series it wants from whatever handlers it holds and
yields one ``Delivered`` frame per decision), a single author body ``decide``,
and a thin inherited ``run`` that consumes ``fetch`` and dispatches: session
gate → author body → submit typed ``Order`` s to the venue → append a
deterministic decision record — and stream that record to the monitor the
instant it is generated (a no-op without an emit hook).

The delivery model is producer-driven, owned by the strategy:

* **Producer side** — the handlers a strategy holds serve closed data on
  request; backtest replays the same served sequence deterministically.
  Producers own timing; there is no clock on the consumer path.
* **Consumer side** — ``fetch`` is an async generator that reads windows from
  those handlers and yields frames. The strategy never polls and never reads a
  clock; it reacts.

The base knows nothing about data: it holds no source, accepts no source, and
reads nothing. A strategy that reads market data owns the handlers it needs as
its own attributes — one handler, or several (bars from one, quotes from
another, a reference series from a third) — because only the strategy knows how
many series its decisions need. Those handlers arrive through the strategy's
own constructor: the subclass declares the parameters, stores them on its own
attributes, and is complete the moment it is constructed. Nothing is attached
to a live instance afterwards, so a strategy can never be in a half-wired
state while it runs.

Who constructs the strategy is the host's business. The live trader and the
backtest driver are composition roots: they own the data handlers for their
environment and build one strategy per configured instance. A host that must
build a strategy it did not write follow that strategy's registered builder
(``quant.strategies.register_strategy(name, cls, build=...)``), which receives
the host's small environment object and returns the constructed instance; a
strategy needing nothing injected registers no builder and is constructed with
no arguments.

The base owns no config schema. A strategy's ``config`` is its own object (its
own dataclass, its own field names): the base stores what it is given and never
reads a field, so nothing downstream can grow a dependency on one strategy's
notion of a risk limit. The same holds inside the base — the account it hands
the author body when a venue reports none is built from a documented module
constant, never from the strategy's config.

Construction validates the declarative surface: callable ``fetch`` and
``decide`` (naming what is missing) and a registered venue id when the strategy
or its config declares one.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pandas as pd

from quant.observability import MonitorEmit, Span, SpanName
from quant.order import Order
from quant.portfolio import Portfolio
from quant.portfolio.base import Fill
from quant.portfolio.portfolio import _ReadOnlyPortfolio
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


#: Starting equity of the synthetic account the author body sees when the venue
#: reports no account at all (a venue stub, or a first boot with nothing
#: attached). It is a property of the engine's last-resort fallback, not of any
#: strategy, so it is a constant here rather than a value read off a config.
_DEFAULT_STARTING_EQUITY = 100_000.0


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


class StrategyBase:
    """One class owning the whole decision pipeline.

    Subclasses carry a ``config`` — their own object, typically a dataclass of
    their own fields with no base class — and the two declarations the run
    needs from it, ``instruments`` and ``venue``. They implement :meth:`fetch`
    (the event-driven data entry, an async generator) and :meth:`decide` (the
    author body returning typed ``Order`` s only), and inherit :meth:`run` plus
    the dispatch record. Construction rejects a strategy missing ``fetch`` or
    ``decide``, or declaring an unregistered venue id — each error names what
    is wrong. The config object itself is never inspected.

    A subclass taking data handlers overrides ``__init__``, stores them, and
    forwards a config to this constructor; the base stores no handler, so the
    subclass's own parameters are the whole wiring surface. The host that runs
    it injects them (see the module docstring): the trader through the
    strategy's registered builder, the backtest driver through
    ``strategy_build``.
    """

    #: Human-readable strategy name (registry key / log prefix).
    name: str = ""
    #: Strategy-owned config: whatever object the strategy decides it needs.
    config: Any = None
    #: Declared typed instruments the strategy trades (from config).
    instruments: list[Any]
    #: Declared venue id the strategy's orders route to.
    venue: str = ""

    def __init__(
        self,
        config: object | None = None,
        *,
        monitor_emit: MonitorEmit | None = None,
    ) -> None:
        # Stored verbatim: a strategy's config is its own business, and a base
        # that type-checked it would force every strategy onto one schema. A
        # subclass that assigns ``self.config`` before calling this keeps it.
        if config is not None:
            self.config = config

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

        self.instruments = list(getattr(self.config, "instruments", None) or [])
        venue = (
            getattr(self.config, "venue", None)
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
        """Data entry: read the series the strategy needs and yield frames.

        The strategy's async generator. It reads whatever windows it wants from
        the handlers it owns (`self.bars.get_data(instrument, kind, cadence,
        start, end)`) and yields one `Delivered` frame per decision at whatever
        cadence/schedule the strategy chooses —
        explicitly NOT bar-driven unless the strategy opts in. A raising body
        aborts the run (there is no per-frame containment above the loop).
        Must be overridden; the base yields nothing and construction rejects
        a subclass that leaves it unimplemented.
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
        Returns the records of this run.
        """
        records: list[dict[str, Any]] = []
        # The generator is closed explicitly: an author's ``finally``/``async
        # with`` cleanup must run when the run ends (including on the exception
        # path), not whenever the surrounding event loop happens to shut down.
        stream = self.fetch(venue, stop=stop, run_start=run_start)
        try:
            async for delivered in stream:
                record = self._dispatch(delivered, venue)
                if record is not None:
                    records.append(record)
        finally:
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
            account = Portfolio(starting_equity=_DEFAULT_STARTING_EQUITY)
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
