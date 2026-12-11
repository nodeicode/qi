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

The shared ``TradingEngine.process_strategy`` loop drives ordering solely
through :meth:`submit` (the typed-order seam); the legacy scheduling/gating
duck surface (``should_run`` / ``data_end_dt`` / ``get_precomputed_signal`` /
``active_positions`` / ``enter`` / ``exit`` / lifecycle hooks / ``record_run``)
is deleted with the engine phasing it served — the engine gates by
per-subscription cadence plus the venue's session calendar.

Failures surface as errors: a broker or reconciliation failure raises rather
than being silently swallowed; only a *gated/rejected* order returns ``None``.
"""

from __future__ import annotations

import datetime
import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import pandas as pd

from quant.data.options import (
    CbboQuoteMissingError,
    OptionQuoteSource,
    format_alpaca_symbol,
    resolve_cbbo_option_snapshot,
)
from quant.instruments.option import (
    IC_ROLES,
    OptionInstrument,
    OptionKind,
    snap_ic_strikes,
)
from quant.order import Order, OrderPriceType
from quant.portfolio import Fill, Portfolio, Side
from quant.utils.time import is_session_eod_bar_utc, session_et_date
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
    filled = _num("filled_qty", order.quantity) or order.quantity
    avg = _num("filled_avg_price", None)
    return FillReport(
        order_id,
        str(status_raw).upper(),
        qty,
        filled,
        max(0.0, qty - filled),
        avg,
    )


def _order_id_of(submitted: object) -> str:
    """The broker order id from an ``Order | dict`` response (either shape)."""
    if isinstance(submitted, dict):
        # An ``object``-narrowed dict has unknown keys; the key type is pinned
        # here (same inline convention as ``AlpacaVenue._pos_value``).
        return str(
            submitted.get("id", "")  # type: ignore[invalid-argument-type]
            or submitted.get("order_id", "")  # type: ignore[invalid-argument-type]
            or ""
        )
    return str(getattr(submitted, "id", "") or "")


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
        option_quote_source: OptionQuoteSource | None = None,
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
        # Live option-quote surface (injected, else resolved off the venue).
        self._injected_quote_source = option_quote_source
        # group_tag -> {role: Fill}: the single 4-leg MLEG fill per composite, so
        # the four per-leg submissions share one broker placement (all-or-nothing).
        self._ic_placed: dict[str, dict[str, Fill]] = {}
        # order_id -> FillReport: reconciled (incl. partial) fill outcomes.
        self._reports: dict[str, FillReport] = {}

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
        # A composite iron-condor leg routes to the MLEG path: the four per-leg
        # submissions share a single all-or-nothing 4-leg broker order (parity
        # with the backtest venue, where the same four legs gate as one condor).
        if (order.addon_data or {}).get("kind") == "iron_condor":
            return self._submit_ic(order, now, reference_price)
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
        # Reconciliation is an injected resolver (the broker's async order
        # surface, or an offline stub). With no resolver, an accepted order is
        # treated as a full fill at the resolved price — the client never
        # invents a partial-fill split without a venue to report it.
        report = (
            self._fill_resolver(order_id, order, client)
            if self._fill_resolver is not None
            else FillReport(
                order_id, "FILLED", order.quantity, order.quantity, 0.0, None
            )
        )
        self._reports[order_id] = report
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

    # ── iron-condor live execution (single 4-leg MLEG order) ─────────────
    def _option_quote_source(self) -> OptionQuoteSource | None:
        """The live option-quote surface (injected, else from the venue).

        An explicitly injected ``OptionQuoteSource`` wins; otherwise the bound
        live venue's own surface (built off its data handler's option client)
        is asked. ``None`` means no surface — an option order cannot be priced
        or placed (it aborts, never fabricates a quote).
        """
        if self._injected_quote_source is not None:
            return self._injected_quote_source
        getter = getattr(self.venue, "option_quote_source", None)
        if getter is not None:
            source = getter()
            if source is not None:
                return source
        return None

    @staticmethod
    def _ic_num(cfg: object | None, name: str, default: float) -> float:
        """A strategy-config numeric knob (``getattr``-safe) with a default."""
        if cfg is None:
            return float(default)
        try:
            value = getattr(cfg, name, None)
            return float(value) if value is not None else float(default)
        except (TypeError, ValueError):
            return float(default)

    @staticmethod
    def _ic_bool(cfg: object | None, name: str, default: bool) -> bool:
        """A strategy-config boolean knob (``getattr``-safe) with a default."""
        if cfg is None:
            return bool(default)
        value = getattr(cfg, name, None)
        return bool(value) if value is not None else bool(default)

    def _config_for_order(self, order: Order) -> object | None:
        """The declaring strategy's config for an order, or ``None``."""
        if order.strategy is None:
            return None
        for s in self._strategies:
            if getattr(s, "name", None) == order.strategy:
                return getattr(s, "config", None)
        return None

    def _utc_now(self) -> pd.Timestamp:
        """Current wall clock as a tz-aware UTC stamp (the live quote as-of)."""
        # ``datetime.UTC`` is unavailable in this interpreter build (see
        # ``AlpacaVenue._minute_key``); ``timezone.utc`` is the portable alias.
        return pd.Timestamp(datetime.datetime.now(datetime.UTC))

    def _submit_ic(
        self, order: Order, now: object, reference_price: float | None
    ) -> Fill | None:
        """Place one iron-condor as a single 4-leg MLEG order (all-or-nothing).

        The composite is expressed as four single-leg ``Order`` submissions
        (roles ``sc/lc/sp/lp`` sharing one ``group_tag``). Each leg recomputes
        the same all-or-nothing credit gate over the live 4-leg quote surface;
        when it passes, exactly ONE 4-leg MLEG order is placed for the group
        and every leg's submission returns its share of that single fill — a
        condor either fills whole or not at all, mirroring the backtest venue
        (parity at the executor seam). ``IC_RECENTER_AT_FILL`` re-snaps strikes
        off the live underlying mark (``reference_price``) before pricing.
        """
        addon = order.addon_data or {}
        role = str(addon.get("role") or "")
        if role not in IC_ROLES or not isinstance(order.instrument, OptionInstrument):
            return None
        group_tag = str(addon.get("group_tag") or "")
        expiry = order.instrument.expiration
        if not expiry:
            return None
        leg_set = {
            r: float(strike) for r, strike in (addon.get("leg_set") or {}).items()
        }
        if set(leg_set) != set(IC_ROLES):
            return None
        underlying = order.instrument.underlying
        ticker = str(getattr(underlying, "symbol", "SPY"))
        source = self._option_quote_source()
        if source is None:
            self._log.warning("[IC] no live option-quote surface; aborting entry")
            return None
        cfg = self._config_for_order(order)
        spot = (
            float(reference_price)
            if reference_price and float(reference_price) > 0
            else 0.0
        )
        if self._ic_bool(cfg, "IC_RECENTER_AT_FILL", False) and spot > 0:
            k_lp, k_sp, k_sc, k_lc = snap_ic_strikes(
                spot,
                self._ic_num(cfg, "IC_OFFSET", 5.0),
                self._ic_num(cfg, "IC_WING", 2.0),
                self._ic_num(cfg, "STRIKE_INCREMENT", 1.0) or 1.0,
            )
            leg_set = {"sc": k_sc, "lc": k_lc, "sp": k_sp, "lp": k_lp}
        legs: list[tuple[str, float]] = [
            ("call" if r in ("sc", "lc") else "put", leg_set[r]) for r in IC_ROLES
        ]
        # As-of is the wall clock at quoting, so the real-time quote row (server
        # stamped microseconds earlier) is always usable — live has no look-ahead.
        asof = self._utc_now()
        try:
            frame = resolve_cbbo_option_snapshot(
                spot, asof, expiry, legs, ticker=ticker, quote_source=source
            )
        except CbboQuoteMissingError:
            self._log.info("[IC] missing live quote leg at %s; aborting entry", asof)
            return None
        surface: dict[str, dict[str, float]] = {}
        for r in IC_ROLES:
            kind = "call" if r in ("sc", "lc") else "put"
            row = frame[
                (frame["option_kind"] == kind) & (frame["strike"] == leg_set[r])
            ].iloc[0]
            surface[r] = {
                "bid": float(row.bid),
                "ask": float(row.ask),
                "mid": float(row.mid),
            }
        if not self._ic_gate_passes(surface, cfg):
            self._log.info("[IC] entry credit gate failed for %s", group_tag)
            return None  # all-or-nothing: every leg reaches the same verdict
        if group_tag in self._ic_placed:
            # Already placed this group this pass: reuse the single MLEG fill.
            return self._ic_placed[group_tag].get(role)
        fills = self._place_ic_mleg(order, leg_set, expiry, ticker, spot, now)
        self._ic_placed[group_tag] = fills
        return fills.get(role)

    def _ic_gate_passes(
        self, surface: dict[str, dict[str, float]], cfg: object | None
    ) -> bool:
        """True when the live 4-leg surface clears the entry credit band.

        Mirrors the backtest venue's all-or-nothing gate: the executable net
        credit (sell-shorts at bid / buy-wings at ask) must clear the
        ``[IC_MIN_CREDIT, IC_MAX_CREDIT]`` band, the post-slip mid credit must
        clear the ``IC_MIN_NET_CREDIT`` floor, and the combo bid/ask spread must
        not exceed ``IC_MAX_SPREAD_PCT`` of the credit — so live and backtest
        reach the same entry verdict from the same surface.
        """
        mid_credit = (surface["sp"]["mid"] + surface["sc"]["mid"]) - (
            surface["lp"]["mid"] + surface["lc"]["mid"]
        )
        combo_spread = sum(surface[r]["ask"] - surface[r]["bid"] for r in IC_ROLES)
        entry_slip = max(
            0.01, self._ic_num(cfg, "IC_FILL_STEP_PCT", 0.10) * combo_spread
        )
        bid_credit = (surface["sp"]["bid"] + surface["sc"]["bid"]) - (
            surface["lp"]["ask"] + surface["lc"]["ask"]
        )
        credit = min(mid_credit - entry_slip, bid_credit)
        if credit <= 0.01:
            return False
        if credit < self._ic_num(cfg, "IC_MIN_CREDIT", 0.13):
            return False
        max_credit = self._ic_num(cfg, "IC_MAX_CREDIT", 0.38)
        if max_credit and credit > max_credit:
            return False
        if credit < self._ic_num(cfg, "IC_MIN_NET_CREDIT", 0.10):
            return False
        max_spread_pct = self._ic_num(cfg, "IC_MAX_SPREAD_PCT", 0.80)
        if max_spread_pct and combo_spread:
            return (combo_spread / credit) <= max_spread_pct
        return True

    @staticmethod
    def _ic_leg_instrument(
        order: Order, role: str, leg_set: dict[str, float]
    ) -> OptionInstrument:
        """The typed ``OptionInstrument`` for one MLEG role's fill."""
        inst = order.instrument
        if not isinstance(inst, OptionInstrument):
            raise TypeError("iron-condor leg order has no option instrument")
        underlying = inst.underlying
        expiry = inst.expiration
        if expiry is None:
            raise TypeError("iron-condor leg order has no option expiration")
        ticker = str(getattr(underlying, "symbol", "SPY"))
        kind = "call" if role in ("sc", "lc") else "put"
        return OptionInstrument(
            symbol=format_alpaca_symbol(ticker, leg_set[role], expiry, kind),
            venue=order.venue,
            underlying=underlying,
            strike=leg_set[role],
            expiration=expiry,
            option_kind=OptionKind(kind),
        )

    def _place_ic_mleg(
        self,
        order: Order,
        leg_set: dict[str, float],
        expiry: str,
        ticker: str,
        spot: float,
        now: object,
    ) -> dict[str, Fill]:
        """Submit one 4-leg MLEG combo and reconcile it into per-leg fills.

        The seller's composite (net credit) sells the two short legs and buys
        the two wings as a single market combo; the reconciled net price is
        stamped on every leg's ``Fill`` so the portfolio holds a full condor
        from one broker order. Returns ``role -> Fill`` for all four roles.
        """
        from alpaca.trading.enums import PositionIntent  # noqa: PLC0415
        from alpaca.trading.requests import (  # noqa: PLC0415
            OptionLegRequest,
            OrderClass,
            OrderRequest,
            OrderSide,
            OrderType,
            TimeInForce,
        )

        client = self._client_for_order(order)
        if client is None:
            raise RuntimeError(f"no broker client to place IC for {ticker}")
        legs: list[OptionLegRequest] = []
        for r in IC_ROLES:
            short = r in ("sc", "sp")
            kind = "call" if r in ("sc", "lc") else "put"
            legs.append(
                OptionLegRequest(
                    symbol=format_alpaca_symbol(ticker, leg_set[r], expiry, kind),
                    ratio_qty=1,
                    side=OrderSide.SELL if short else OrderSide.BUY,
                    position_intent=(
                        PositionIntent.SELL_TO_OPEN
                        if short
                        else PositionIntent.BUY_TO_OPEN
                    ),
                )
            )
        req = OrderRequest(
            symbol=ticker,
            qty=1,
            side=OrderSide.SELL,
            type=OrderType.MARKET,
            time_in_force=TimeInForce.DAY,
            order_class=OrderClass.MLEG,
            legs=legs,
        )
        submitted = client.submit_order(req)
        order_id = _order_id_of(submitted)
        if not order_id:
            raise RuntimeError(f"broker returned no order id for IC {ticker}")
        report = (
            self._fill_resolver(order_id, order, client)
            if self._fill_resolver is not None
            else FillReport(order_id, "FILLED", 1.0, 1.0, 0.0, None)
        )
        self._reports[order_id] = report
        if report.filled_qty <= 0:
            raise RuntimeError(f"IC order {order_id} reported no fill")
        price = report.avg_price
        if price is None:
            price = spot if spot > 0 else None
        if price is None or float(price) <= 0:
            raise RuntimeError(f"IC order {order_id} filled without a positive price")
        price = float(price)
        fills: dict[str, Fill] = {}
        for r in IC_ROLES:
            short = r in ("sc", "sp")
            fills[r] = Fill(
                venue=order.venue,
                symbol=format_alpaca_symbol(
                    ticker, leg_set[r], expiry, "call" if r in ("sc", "lc") else "put"
                ),
                side=Side.SELL if short else Side.BUY,
                qty=1.0,
                price=price,
                strategy=order.strategy,
                instrument=self._ic_leg_instrument(order, r, leg_set),
                timestamp=now,
                order_id=order_id,
                addon_data=dict(order.addon_data or {}) | {"role": r},
            )
            if self._portfolio is not None:
                self._portfolio.apply_fill(fills[r])
        return fills

    def _is_expired(self, inst: OptionInstrument, now: object) -> bool:
        """True when an option position has reached expiry (date or EOD).

        Expiry-day settlement mirrors the backtest venue: an option settled the
        day after its expiration date, or on the expiry day's final bar (at/after
        the 15:30 ET EOD session).
        """
        exp = inst.expiration
        if not exp:
            return False
        today = session_et_date(now)
        if str(exp) < today:
            return True
        if str(exp) == today:
            return is_session_eod_bar_utc(now)
        return False

    def settle_expired(self, now: object | None = None) -> list[str]:
        """Flat every open option position whose expiry has been reached.

        Live accounts are broker-authoritative and Alpaca auto-settles expired
        contracts, so this only progresses the local Qi ``Portfolio`` projection
        (the next ``reconstruct_portfolio`` would drop the same contracts). For
        each open option position past expiry (next-day, or on the expiry day's
        EOD bar) a zero-valued closing Fill is booked so the leg leaves the open
        set; returns the settled option symbols.
        """
        if self._portfolio is None or now is None:
            return []
        settled: list[str] = []
        for pos in list(self._portfolio.open_positions()):
            inst = pos.instrument
            if not isinstance(inst, OptionInstrument):
                continue
            if not self._is_expired(inst, now):
                continue
            close = Fill(
                venue=pos.venue,
                symbol=pos.symbol,
                side=Side.BUY if pos.signed_qty < 0 else Side.SELL,
                qty=abs(pos.signed_qty),
                price=0.0,
                strategy=pos.strategy,
                instrument=inst,
                timestamp=now,
                addon_data={"reason": "expiry_settlement"},
            )
            self._portfolio.apply_fill(close)
            settled.append(pos.symbol)
        return settled

    def _venue_or_none(self) -> Venue | None:
        """The live venue currently bound (swap-able for a session stub)."""
        return self.venue
