"""Live venue execution client — the live venue's broker-bound client.

The single execution client the live venue (``AlpacaVenue``) holds alongside
its session calendar and data source. It owns:

* **gated submission** — a typed order is checked against the venue's session
  (market open / entry window) before any broker call; a gated order returns
  ``None`` (rejected in the decision transcript) and never reaches the broker
  or the Portfolio,
* **fill reconciliation** — after placement the venue reports the order's
  outcome (full / partial fill, filled average price, remaining quantity),
  tracked per order id and reported via :meth:`LiveExecutionClient.order_report`,
* **portfolio feed** — every reconciled fill (partial or full) streams through
  the same ``Portfolio`` machinery the backtest venue uses, so the strategy
  reads live fills in the identical position schema (parity by construction).

The strategy run drives ordering solely through :meth:`submit` (the typed-order
seam); the legacy scheduling/gating duck surface (``should_run`` /
``data_end_dt`` / ``get_precomputed_signal`` / ``active_positions`` /
``enter`` / ``exit`` / lifecycle hooks / ``record_run``) is deleted with the
node pipeline it served — frame gating is the strategy's own schedule plus the
venue's session calendar.

Failures surface as errors: a broker or reconciliation failure raises rather
than being silently swallowed; only a *gated/rejected* order returns ``None``.
"""

from __future__ import annotations

import datetime
import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Any

from quant.order import Order, OrderPriceType
from quant.portfolio import Fill, Portfolio, Side
from quant.venue.base import Venue

if TYPE_CHECKING:
    from alpaca.trading.client import TradingClient


@dataclass(frozen=True)
class FillReport:
    """Reconciled outcome of one submitted live order (venue-reported).

    ``requested_qty`` is what the broker accepted, ``filled_qty`` what actually
    printed (equal for a full fill, less for a partial fill), ``remaining_qty``
    what is still open on the order, ``status`` the venue's order status, and
    ``avg_price`` the venue-reported average fill price (``None`` when the
    venue did not surface one).
    """

    order_id: str
    status: str
    requested_qty: float
    filled_qty: float
    remaining_qty: float
    avg_price: float | None


def broker_fill_resolver(
    order_id: str, order: Order, client: TradingClient
) -> FillReport:
    """Reconcile a submitted order from the broker's async order surface.

    The venue-owned default resolver: reads ``client.get_order_by_id`` and
    reports the venue's filled/partial state. A stub/offline client (no usable
    status string) is treated as a full fill at the resolved price —
    reconciliation only splits a partial fill when the venue actually says so.
    ``client`` is duck-typed (any object exposing ``get_order_by_id``) so the
    resolver stays broker-implementation-agnostic here.
    """
    raw = None
    get_order = getattr(client, "get_order_by_id", None)
    if get_order is not None:
        raw = get_order(order_id)
    status_raw = (
        raw.get("status") if isinstance(raw, dict) else getattr(raw, "status", None)
    )
    if not isinstance(status_raw, str) or not status_raw:
        return FillReport(order_id, "FILLED", order.quantity, order.quantity, 0.0, None)

    def _num(name: str, default: float | None) -> float | None:
        value = raw.get(name) if isinstance(raw, dict) else getattr(raw, name, None)
        if value is None:
            return default
        try:
            return float(value)
        except (TypeError, ValueError):
            return default

    qty = _num("qty", order.quantity) or order.quantity
    # A missing ``filled_qty`` means nothing has filled yet, never a full fill: a
    # broker that has only accepted the order omits it, and the old default made
    # an accepted order look completely filled.
    filled = _num("filled_qty", 0.0) or 0.0
    avg = _num("filled_avg_price", None)
    return FillReport(
        order_id,
        str(status_raw).upper(),
        qty,
        filled,
        max(0.0, qty - filled),
        avg,
    )


class OrderState(StrEnum):
    """Where one order stands between placement and its terminal outcome.

    A broker fills asynchronously: an accepted order is not a fill, and a filled
    order may not yet report its price. Tracking the transitions is what lets the
    client wait for the report instead of either inventing a price or discarding
    a fill it cannot price.
    """

    PLACED = "placed"
    PARTIALLY_FILLED = "partially_filled"
    FILLED = "filled"
    REJECTED = "rejected"
    CANCELED = "canceled"
    EXPIRED = "expired"

    @property
    def terminal(self) -> bool:
        return self in {
            OrderState.FILLED,
            OrderState.REJECTED,
            OrderState.CANCELED,
            OrderState.EXPIRED,
        }

    @classmethod
    def from_broker(cls, status: object) -> OrderState:
        """Map a broker status string onto a state; unknown reads as placed."""
        raw = str(status or "").upper()
        if "PARTIAL" in raw:
            return cls.PARTIALLY_FILLED
        if raw in {"FILLED", "FULLY_FILLED"}:
            return cls.FILLED
        if "REJECT" in raw:
            return cls.REJECTED
        if "CANCEL" in raw:
            return cls.CANCELED
        if "EXPIRED" in raw:
            return cls.EXPIRED
        return cls.PLACED


@dataclass(frozen=True)
class OrderUpdate:
    """One transition of one order, stamped when the client observed it."""

    order_id: str
    state: OrderState
    filled_qty: float
    avg_price: float | None
    status: str
    observed_at: datetime.datetime


class OrderJourney:
    """Every order this client placed, from submission to terminal state.

    The broker is the authority on the *fill*; this is the authority on what the
    client has observed about it. A caller can therefore ask what happened to an
    order it no longer holds, which is the difference between "no fill" and
    "filled, price not yet reported".
    """

    def __init__(self) -> None:
        self._updates: dict[str, list[OrderUpdate]] = {}

    @staticmethod
    def state_for(
        status: object, filled_qty: float, requested_qty: float
    ) -> OrderState:
        """The state a report implies, quantity first.

        A broker can report ``filled_qty`` while still calling the order
        ``accepted`` or ``new``. Quantity is the fact that decides whether a fill
        happened, so it wins over the label; the label is used only when no
        quantity has arrived.
        """
        if filled_qty > 0:
            if requested_qty > 0 and filled_qty + 1e-9 < requested_qty:
                return OrderState.PARTIALLY_FILLED
            return OrderState.FILLED
        return OrderState.from_broker(status)

    def record(
        self,
        order_id: str,
        state: OrderState,
        *,
        filled_qty: float = 0.0,
        avg_price: float | None = None,
        status: str = "",
    ) -> OrderUpdate:
        update = OrderUpdate(
            order_id=order_id,
            state=state,
            filled_qty=float(filled_qty),
            avg_price=None if avg_price is None else float(avg_price),
            status=str(status or ""),
            observed_at=datetime.datetime.now(datetime.UTC),
        )
        self._updates.setdefault(order_id, []).append(update)
        return update

    def updates(self, order_id: str) -> list[OrderUpdate]:
        return list(self._updates.get(order_id, ()))

    def state(self, order_id: str) -> OrderState | None:
        history = self._updates.get(order_id)
        return history[-1].state if history else None

    def open_orders(self) -> list[str]:
        """Orders placed but not yet in a terminal state."""
        return [
            order_id
            for order_id, history in self._updates.items()
            if not history or not history[-1].state.terminal
        ]

    def summary(self) -> dict[OrderState, int]:
        counts: dict[OrderState, int] = {}
        for history in self._updates.values():
            if history:
                counts[history[-1].state] = counts.get(history[-1].state, 0) + 1
        return counts


class LiveExecutionClient:
    """Live execution client: gated submission + partial-fill reconciliation.

    All external bindings are injected explicitly (venue, broker clients,
    strategy basket, portfolio, logger, lock, persistence-free) so the client
    is self-contained and testable without broker credentials.
    """

    def __init__(
        self,
        *,
        venue: Venue | None = None,
        clients: dict[str, TradingClient] | None = None,
        strategies: list[Any] | None = None,
        portfolio: Portfolio | None = None,
        logger: logging.Logger | None = None,
        lock: threading.RLock | None = None,
        # Defaults to the venue-owned broker resolver; an explicit ``None``
        # keeps the no-resolver full-fill fallback for offline/adhoc clients.
        fill_resolver: (
            Callable[[str, Order, TradingClient], FillReport] | None
        ) = broker_fill_resolver,
        price_source: Callable[[Order], float | None] | None = None,
        # How long to wait for a filled order to report its price. A broker
        # accepts an order before the fill settles, so a single immediate read
        # sees filled_qty>0 with no price and would otherwise have to guess.
        fill_timeout_s: float = 3.0,
        fill_poll_s: float = 0.1,
    ) -> None:
        self.venue: Venue | None = venue
        # Shared collections are kept by reference (when passed) so the trader's
        # live mutation (config-sync strategy churn) flows through the same
        # objects instead of silently forking.
        self._clients = clients if clients is not None else {}
        self._strategies = strategies if strategies is not None else []
        self._portfolio = portfolio
        self._log = logger or logging.getLogger(__name__)
        self._lock = lock or threading.RLock()
        self._fill_resolver = fill_resolver
        self._price_source = price_source
        # order_id -> FillReport: reconciled (incl. partial) fill outcomes.
        self._reports: dict[str, FillReport] = {}
        # order_id -> every observed transition, placement to terminal state.
        self._journey = OrderJourney()
        self._fill_timeout_s = float(fill_timeout_s)
        self._fill_poll_s = float(fill_poll_s)

    # ── Typed-order seam (Live orders … venue-bound clients)
    def submit(
        self,
        order: Order,
        *,
        now: datetime.datetime | None = None,
        cadence: str | None = None,
        reference_price: float | None = None,
    ) -> Fill | None:
        """Gate, place, and reconcile *order*.

        Verifies the venue session (market open / entry window) before any
        broker call — a gated order returns ``None`` (rejected) and never
        reaches the broker or the Portfolio. ``now`` is the tick timestamp the
        session gate is checked against (``None`` skips the clock gate — the
        broker still validates); ``cadence`` is accepted for shared-loop parity
        with the backtest client and is not used live. The venue's reported
        fill (full or partial) is applied to the Portfolio and returned as a
        ``Fill`` bearing the filled quantity. Broker/reconciliation failures
        raise so they surface as errors rather than silent no-ops.
        """
        allowed, reason = self._gate_allows(order, now)
        if not allowed:
            self._log.info(
                "[%s] order %s rejected: %s",
                order.strategy,
                order.instrument.symbol,
                reason,
            )
            return None
        # Qty floor aligned with the backtest seam (fractional fills are
        # simulated identically): the broker accepts any positive magnitude,
        # so only a non-positive order is rejected here. The Order boundary
        # already rejects negative / non-finite quantities upstream.
        if float(order.quantity) <= 0:
            self._log.warning(
                "[%s] order %s has qty %s <= 0 — skipped",
                order.strategy,
                order.instrument.symbol,
                order.quantity,
            )
            return None
        try:
            return self._place_and_reconcile(order, now, reference_price)
        except Exception:
            self._log.exception(
                "[%s] live submission failed for %s",
                order.strategy,
                order.instrument.symbol,
            )
            raise

    def order_report(self, order_id: str) -> FillReport | None:
        """Reconciled outcome of the (possibly partial) submitted *order_id*."""
        return self._reports.get(order_id)

    def order_state(self, order_id: str) -> OrderState | None:
        """Where *order_id* stands, or ``None`` if this client never placed it."""
        return self._journey.state(order_id)

    def order_journey(self, order_id: str) -> list[OrderUpdate]:
        """Every transition observed for *order_id*, in order."""
        return self._journey.updates(order_id)

    def open_orders(self) -> list[str]:
        """Orders placed but not yet terminal — the set to reconcile by hand."""
        return self._journey.open_orders()

    # ── Internals ─────────────────────────────────────────────────────────
    def _gate_allows(
        self, order: Order, now: datetime.datetime | None
    ) -> tuple[bool, str]:
        """True when the venue session permits an entry at *now*.

        Fails closed: when the session lookup itself errors (calendar down),
        the order is rejected rather than placed into an unknown market. ``now``
        is ``None`` only for deferred calls made outside a tick — those skip the
        clock gate (the broker still validates).
        """
        venue = self._venue_or_none()
        if venue is None or now is None:
            # No wired venue or no tick timestamp: the session gate cannot be
            # evaluated, so it is skipped (the broker still validates). Make
            # the bypass audible — never a silent allow.
            self._log.warning(
                "session gate bypassed for %s order (venue=%s, now=%s)",
                order.instrument.symbol,
                "none" if venue is None else "wired",
                "none" if now is None else "set",
            )
            return True, ""
        try:
            if not venue.allows_entry_at(now):
                return False, (
                    f"venue '{getattr(venue, 'id', 'live')}' is not open for "
                    f"entries at {now}"
                )
        except Exception as exc:  # calendar failure is not a trading signal
            self._log.warning(
                "session gate failed at %s (%s); rejecting order %s",
                now,
                exc,
                order.instrument.symbol,
            )
            return False, f"session lookup failed: {exc}"
        return True, ""

    def _place_and_reconcile(
        self, order: Order, now: datetime.datetime | None, reference_price: float | None
    ) -> Fill:
        """Place the order on the broker and apply its reconciled fill."""
        client = self._client_for_order(order)
        if client is None:
            raise RuntimeError(
                f"no broker client to place order for {order.instrument.symbol}"
            )
        order_id = self._submit_to_broker(order, client)
        self._journey.record(order_id, OrderState.PLACED, status="accepted")
        # Reconciliation is an injected resolver (the broker's async order
        # surface, or an offline stub). With no resolver, an accepted order is
        # treated as a full fill at the resolved price — the client never
        # invents a partial-fill split without a venue to report it.
        report = self._await_report(order_id, order, client)
        self._reports[order_id] = report
        self._journey.record(
            order_id,
            self._journey.state_for(
                report.status, report.filled_qty, report.requested_qty
            ),
            filled_qty=report.filled_qty,
            avg_price=report.avg_price,
            status=str(report.status),
        )
        if report.filled_qty <= 0:
            raise RuntimeError(
                f"order {order_id} for {order.instrument.symbol} reported no "
                f"fill (status={report.status})"
            )
        price = report.avg_price
        if price is None:
            price = reference_price
        if price is None and order.price_type is OrderPriceType.LIMIT:
            price = order.price
        if price is None and self._price_source is not None:
            price = self._price_source(order)
        if price is None or float(price) <= 0:
            raise RuntimeError(
                f"order {order_id} filled without a reportable positive price"
            )
        fill = Fill(
            venue=order.venue,
            symbol=order.instrument.symbol,
            side=order.side,
            qty=float(report.filled_qty),
            price=float(price),
            strategy=order.strategy,
            instrument=order.instrument,
            timestamp=now,
            order_id=order_id,
            addon_data=dict(order.addon_data or {}),
        )
        if self._portfolio is not None:
            self._portfolio.apply_fill(fill)
        return fill

    def _await_report(
        self, order_id: str, order: Order, client: TradingClient
    ) -> FillReport:
        """Poll the broker's report until it carries a usable price.

        An accepted order is not yet a fill, and a fill may arrive before its
        price does. Reading once and raising discards a fill the account already
        holds, so the poll waits for the price and records each state it sees; a
        terminal status or the deadline ends it.
        """
        if self._fill_resolver is None:
            return FillReport(
                order_id, "FILLED", order.quantity, order.quantity, 0.0, None
            )
        deadline = datetime.datetime.now(datetime.UTC) + datetime.timedelta(
            seconds=self._fill_timeout_s
        )
        report = self._fill_resolver(order_id, order, client)
        while True:
            priced = report.filled_qty > 0 and (report.avg_price or 0) > 0
            # A fill is terminal but may still be unpriced: keep waiting for the
            # price rather than returning a fill the ledger cannot book. Only a
            # failed state ends the wait early.
            failed = OrderState.from_broker(report.status) in {
                OrderState.REJECTED,
                OrderState.CANCELED,
                OrderState.EXPIRED,
            }
            if priced or failed or datetime.datetime.now(datetime.UTC) >= deadline:
                return report
            self._journey.record(
                order_id,
                self._journey.state_for(
                    report.status, report.filled_qty, report.requested_qty
                ),
                filled_qty=report.filled_qty,
                avg_price=report.avg_price,
                status=str(report.status),
            )
            time.sleep(self._fill_poll_s)
            report = self._fill_resolver(order_id, order, client)

    def _submit_to_broker(self, order: Order, client: TradingClient) -> str:
        """Place the (market or limit) order; return the broker order id."""
        from alpaca.trading.requests import (  # heavy import — keep lazy  # noqa: PLC0415
            LimitOrderRequest,
            MarketOrderRequest,
            OrderSide,
            TimeInForce,
        )

        side_enum = OrderSide.BUY if order.side is Side.BUY else OrderSide.SELL
        common = {
            "symbol": order.instrument.symbol,
            "qty": order.quantity,
            "side": side_enum,
            "time_in_force": TimeInForce.DAY,
        }
        if order.price_type is OrderPriceType.LIMIT and order.price is not None:
            req = LimitOrderRequest(**common, limit_price=float(order.price))
        else:
            req = MarketOrderRequest(**common)
        submitted = client.submit_order(req)
        if isinstance(submitted, dict):
            order_id = str(submitted.get("id", "") or "")
        else:
            order_id = str(getattr(submitted, "id", "") or "")
        if not order_id:
            raise RuntimeError(
                f"broker returned no order id for {order.instrument.symbol}"
            )
        return order_id

    def _client_for(self, strategy: object) -> TradingClient | None:
        """Broker client bound to *strategy*'s declared account, or None."""
        name = getattr(strategy, "client_name", None)
        if not isinstance(name, str):
            return None
        return self._clients.get(name)

    def _client_for_order(self, order: Order) -> TradingClient | None:
        """Broker client for an order's declaring strategy — never a silent default.

        A strategy name on the order must resolve to that strategy's bound
        client: a name that matches nothing in the wired basket is a
        misrouting hazard (the order would trade on the wrong account) and
        raises. Only an order without a strategy name, or a venue with no
        strategy basket wired at all (direct seam use), falls back to the
        first registered client — and that fallback logs a warning so it is
        never silent. An empty client ledger still resolves ``None`` and fails
        loudly upstream.
        """
        if order.strategy is not None:
            for s in self._strategies:
                if getattr(s, "name", None) == order.strategy:
                    return self._client_for(s)
            if self._strategies:
                wired = ", ".join(getattr(s, "name", "?") for s in self._strategies)
                raise RuntimeError(
                    f"order strategy {order.strategy!r} is not among the wired "
                    f"strategies ({wired})"
                )
        self._log.warning(
            "[%s] no matching wired strategy; routing %s order to the first "
            "registered client",
            order.strategy,
            order.instrument.symbol,
        )
        return next(iter(self._clients.values()), None)

    def _venue_or_none(self) -> Venue | None:
        """The live venue currently bound (swap-able for a session stub)."""
        return self.venue
