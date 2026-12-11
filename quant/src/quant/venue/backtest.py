"""BacktestVenue — a simulation-timeline venue.

State is answered exclusively from the *injected* simulation ``now`` + the
configured window — never the host wall clock — so the same simulated
timestamp always yields the same open/closed answer, independent of when or
where the run executes (determinism). A ``calendar`` may mark specific days
closed (e.g. holidays); with no calendar the venue is open during its hours.

``BacktestExecutionClient`` is this venue's execution client and the only
backtest fill simulator. It owns the run ledger (active positions, trade log,
running equity) and speaks two surfaces:

* the typed-order seam — ``submit(order)`` simulates a fill from the closed
  bar's tradable price (limit-crossing rules), and
* the engine-facing duck surface the shared ``process_strategy`` loop drives
  (``should_run`` / ``record_run`` / ``data_end_dt`` /
  ``get_precomputed_signal`` / ``enter`` / ``exit`` / lifecycle hooks, plus
  ``force_close_remaining`` for end-of-run) and the venue-owned condor exit
  hook ``manage_groups``, so fills price on closed tradable bars, honor the
  entry/exit timing rules, and record into the same ledger that
  ``Backtester.compute_equity_curve`` / ``calculate_performance_metrics``
  read.

The iron-condor composite lives here in the venue: entry legs submitted as
ordinary single-leg ``Order`` objects that carry a shared composite identity in
their ``addon_data`` (``kind="iron_condor"``, ``group_tag``, ``role``,
``leg_set``) are executed with the reference credit math + all-or-nothing
gates on the aggregate credit, and the venue owns the group's exits
(proximity / max-hold / expiry EOD / expiration auto-liquidation) through
``manage_groups``.  Groups are recovered at each call by scanning the open
positions for a shared ``addon_data["group_tag"]`` — there is no separate
group ledger, so a condor survives snapshots and partial-restores naturally.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import time
from typing import Any

import pandas as pd

from quant.data.options import (
    CbboQuoteMissingError,
    OptionQuoteSource,
    resolve_cbbo_option_snapshot,
)
from quant.instruments.base import Instrument
from quant.instruments.option import (
    IC_ROLES,
    OptionInstrument,
    OptionKind,
    snap_ic_strikes,
)
from quant.order import Order, OrderPriceType, make_order
from quant.portfolio import Fill, Portfolio, Position, Side
from quant.utils.fills import apply_slippage, calculate_fill_time, tradable_close_at
from quant.utils.strategy_config import BaseStrategyConfig
from quant.utils.time import (
    et_wall_to_utc_naive,
    is_session_eod_bar_utc,
    session_et_date,
)
from quant.venue.base import (
    DEFAULT_CLOSE,
    DEFAULT_OPEN,
    BaseVenue,
    CalendarProtocol,
    DataSourceProtocol,
    ExecutionClientProtocol,
)


def _leg_opt(pos: Position) -> OptionInstrument:
    """The typed option instrument of an iron-condor leg position.

    Every condor leg position is opened from an option fill, so its instrument
    is always an ``OptionInstrument``; the helper narrows the base ``Instrument |
    None`` type for the strict type-checker and fails loudly if that ever
    stops being true.
    """
    inst = pos.instrument
    if not isinstance(inst, OptionInstrument):
        raise TypeError("iron-condor leg position has no option instrument")
    return inst


def _leg_kind(pos: Position) -> str:
    """Option kind string ("call"/"put") of an iron-condor leg position."""
    kind = _leg_opt(pos).option_kind
    if kind is None:  # pragma: no cover - a condor leg's option kind is set
        raise TypeError("iron-condor leg position has no option kind")
    return kind.value


def _leg_strike(pos: Position) -> float:
    """Strike of an iron-condor leg position as a finite float."""
    strike = _leg_opt(pos).strike
    if strike is None:  # pragma: no cover - a condor leg always has a strike
        raise TypeError("iron-condor leg position has no strike")
    return float(strike)


class BacktestExecutionClient:
    """Backtest fill engine: typed ``Order`` -> simulated fill + run ledger.

    The backtest venue's execution client simulates the fill for every order
    the engine submits (typed ``submit`` seam) and for every entry/exit the
    shared per-bar loop dispatches (the duck surface absorbed into this
    client). Fills price on the closed signal bar's *tradable* close — the
    engine feeds the closed bar's price, so the author body ran on adjusted
    bars while the fill is in tradable space — honor the entry/exit timing
    rules (``T+I+DATA_DELAY`` with slippage), and record into the injected
    run ledger (positions, ``trade_log``, ``running_equity``) from which the
    backtester computes the equity curve and performance metrics.

    An option leg is never priced from its underlying tradable close: every
    option fill (entry, intraday exit, force-close) reads the real CBBO
    two-sided quote-surface row for that leg at the fill stamp.  A leg the
    quote source cannot price aborts the fill — the close is deferred and the
    condor rides on to its intrinsic expiry settlement, where the reference
    books most of its PnL.

    The ledger lists are injected by reference, so ``Backtester`` keeps its
    own ``trade_log`` / positions attributes and reads the run's results back
    from this client after ``force_close_remaining``.

    Gating: an order outside the fill rules is not filled and never touches
    the portfolio — a MARKET order fills at the tradable price; a LIMIT order
    fills only when the limit is crossed (BUY: market <= limit; SELL: market
    >= limit); an order with no resolvable positive price (or an unfilled
    limit) reports ``None``. Entry-window/direction gating lives on the
    engine's shared entry gate; session gating arrives with subscription
    cadence scheduling.
    """

    def __init__(
        self,
        *,
        config: BaseStrategyConfig | None = None,
        ticker: str | None = None,
        logger: logging.Logger | None = None,
        df_manage: pd.DataFrame | None = None,
        active_positions: list | None = None,
        trade_log: list | None = None,
        starting_equity: float = 0.0,
        running_equity: float = 0.0,
        portfolio: Portfolio | None = None,
        venue: str = "backtest",
        update_reason_stats: Callable[[dict], None] | None = None,
        price_source: Callable[[Order], float | None] | None = None,
        quote_source: OptionQuoteSource | None = None,
    ) -> None:
        self.config = config
        self.ticker = ticker
        self._log = logger or logging.getLogger(__name__)

        # Bar data (manage resolution) the shared loop consumes.
        self.df_manage: pd.DataFrame = (
            df_manage if df_manage is not None else pd.DataFrame()
        )

        # Shared mutable run ledger (injected by reference from the Backtester).
        self._active_positions: list = (
            active_positions if active_positions is not None else []
        )
        self.trade_log: list = trade_log if trade_log is not None else []
        self.starting_equity: float = float(starting_equity)
        self._running_equity: float = float(running_equity)

        # Portfolio-collecting mode: simulated fills stream into this Portfolio
        # (the same primitives as live).
        self.portfolio = portfolio
        self.venue = venue
        self._update_reason_stats: Callable[[dict], None] = (
            update_reason_stats if update_reason_stats is not None else lambda _t: None
        )

        # Typed-order seam: resolves the tradable price for ``submit(order)``.
        self._price_source: Callable[[Order], float | None] = price_source or (
            lambda _order: None
        )
        # Option-quote source for fill pricing (see ``_ic_quote_source``).
        self._quote_source: OptionQuoteSource | None = quote_source
        # Fill-clock cadence default (overridden per submission by the engine).
        self._cadence: str = "1h"

    # ── Ledger sync (Backtester reads these after the run) ────────────────
    @property
    def running_equity(self) -> float:
        return self._running_equity

    @property
    def _fill_config(self) -> BaseStrategyConfig | None:
        """Strategy config the fill path reads fill knobs from.

        The backtest fill path prices and clocks fills from strategy-owned
        knobs (``DATA_DELAY``) plus the entry/exit tick cadence the engine
        passes per submission; ``None`` when no strategy config is attached.
        """
        return self.config

    def _data_delay(self) -> int:
        """Strategy-config ``DATA_DELAY`` (minutes), 0 when unset."""
        cfg = self._fill_config
        try:
            return max(0, int(getattr(cfg, "DATA_DELAY", 0) or 0))
        except (TypeError, ValueError):
            return 0

    # ── iron-condor shared helpers ────────────────────────────────────────
    def _ic_knobs(self) -> dict[str, Any]:
        """Option credit/spread/settlement knobs read off the strategy config.

        Every knob defaults to its champion value when the config omits it, so
        the venue is deterministic against a bare config and a full one alike.
        ``entry_fee_ps`` and ``exit_commission_ps`` convert contract-dollar
        commodities to per-share using the $100 SPY option multiplier.
        """
        cfg = self._fill_config

        def _num(name: str, default: float) -> float:
            try:
                value = getattr(cfg, name, None)
                return float(value) if value is not None else float(default)
            except (TypeError, ValueError):
                return float(default)

        def _bool(name: str, default: bool) -> bool:
            value = getattr(cfg, name, None)
            return bool(value) if value is not None else bool(default)

        # A condor has 4 legs; each closing contract pays ``IC_COMM_PER_LEG``
        # contract dollars once, so the per-share charge against the $100
        # multiplier is ``8 x comm / 100``.
        return {
            "min_credit": _num("IC_MIN_CREDIT", 0.13),
            "max_credit": _num("IC_MAX_CREDIT", 0.38),
            # Net-credit floor after the reference's tiny per-contract entry
            # fee, and a combo-spread-to-credit cap so an illiquid surface
            # never fills.
            "min_net_credit": _num("IC_MIN_NET_CREDIT", 0.10),
            "max_spread_pct": _num("IC_MAX_SPREAD_PCT", 0.80),
            # Per-share entry fee subtracted before the net-credit floor: the
            # fee is charged only once at the close (as the aggregate 2x4xcomm),
            # never per-leg at entry, so this is a leaving-the-door margin.
            "entry_fee_ps": _num("IC_COMM_PER_LEG", 0.02) * 4.0 / 100.0,
            # Exit-fill convention: a timed credit/spread close uses MID +/-
            # a combo-spread slip (the exit floor is $0.02, the entry floor
            # $0.01), and a same-day expiry close settles at intrinsic.
            "fill_step_pct": _num("IC_FILL_STEP_PCT", 0.10),
            "exit_slip_mult": _num("IC_EXIT_SLIP_MULT", 1.0),
            "ask_debit_exit": _bool("IC_ASK_DEBIT_EXIT", True),
            "wing": _num("IC_WING", 2.0),
            "pin_tolerance": _num("IC_PIN_RISK_TOLERANCE", 1.0),
            "near_pin_floor": _num("IC_NEAR_PIN_FLOOR", 0.10),
            "alpaca_sellout": _bool("IC_ALPACA_SELLOUT", True),
            # Expiry-day auto-liquidation footprint (Alpaca "Options Expiration
            # & 0 DTE FAQ"): the near-the-money band is 0.5% of the underlying
            # (slightly ITM or OTM), the sellout onset is keyed by contract type
            # (3:45 PM ET broad ETFs / 3:30 PM ET equity), and an unquotable
            # liquidated short falls back to intrinsic + a time-value floor.
            "sellout_atm_pct": _num("IC_SELLOUT_ATM_PCT", 0.005),
            "sellout_hour": _num("IC_SELLOUT_HOUR_ET", 15),
            "sellout_minute": _num("IC_SELLOUT_MINUTE_ET", 45),
            "sellout_tv_floor": _num("IC_SELLOUT_TV_FLOOR", 0.15),
            # Per-share exit commission: the reference closes a 4-leg condor
            # for ``2 x 4 x IC_COMM_PER_LEG`` total contract dollars (0.16 at
            # the 0.02 champion rate) regardless of contract count.
            "exit_commission_ps": _num("IC_COMM_PER_LEG", 0.02) * 8.0 / 100.0,
        }

    def _ic_underlying_spot(self, fill_time: pd.Timestamp) -> float | None:
        """Underlying tradable close at/after *fill_time* (or ``None``)."""
        df_entry = self._slice_manage(start=fill_time)
        if df_entry.empty:
            return None
        spot = tradable_close_at(df_entry.iloc[0])
        if spot is None or spot <= 0:
            return None
        return float(spot)

    def _ic_entry_recenter_spot(self, fill_time: pd.Timestamp) -> float | None:
        """Tradable close of the last 15m bar completed before the fill stamp.

        A 15m bar stamped *t* closes at *t+15m*; a fill at the fill clock is
        priced off the most recent bar whose close is strictly before that
        stamp (no intra-bar lookahead), which is the spot anchor the credit and
        exit marks key on.  Falls back to the at/after row only when the day
        has no earlier bar so a group is never stranded without a spot.
        """
        df = self._slice_manage(end=fill_time)
        prior = df[df.index < pd.Timestamp(fill_time)] if not df.empty else df
        if not prior.empty:
            return tradable_close_at(prior.iloc[-1])
        return self._ic_underlying_spot(fill_time)

    def _ic_quote_source(self) -> OptionQuoteSource | None:
        """The venue's option-quote source for fill pricing, or ``None``.

        An injectable ``OptionQuoteSource`` resolves each leg's real two-sided
        quote for fill pricing (the Alpaca surface wraps the venue's
        ``OptionHistoricalDataClient``; a deterministic source serves the
        backtest and tests offline). ``None`` means every option fill is
        unpriced and aborts (missing-leg), so a bare venue never fabricates a
        price.
        """
        return self._quote_source

    def _ic_leg_set(self, order: Order) -> dict[str, float]:
        """The shared ``{role: strike}`` strike map carried on a composite leg."""
        return dict((order.addon_data or {}).get("leg_set") or {})

    def _ic_signal_bar_ts(
        self, now_ts: pd.Timestamp, cadence: str
    ) -> pd.Timestamp | None:
        """Stamp of the signal bar that this serving tick just closed (or ``None``).

        A 15m bar stamped *T* closes at *T+15m* and is served by the engine at
        the first later tick (``T+30m`` on this cadence), so the strategy saw
        ``T`` as its last bar while the engine's serving tick is already at
        ``T+30m``.  The composite entry clock is ``signal T + INTERVAL +
        DATA_DELAY``, anchored on that decision bar rather than the serving
        tick — anchoring on the tick shifts every fill a full interval late.
        The latest bar whose close is strictly before *now_ts* is exactly the
        bar served this tick; ``None`` when no such bar exists (a direct seam
        call with no manage frame, where the caller falls back to *now_ts*).
        """
        if not isinstance(self.df_manage, pd.DataFrame) or self.df_manage.empty:
            return None
        try:
            closed_by = now_ts - pd.Timedelta(cadence)
        except Exception:
            return None
        prior = self.df_manage[self.df_manage.index < closed_by]
        if prior.empty:
            return None
        return pd.Timestamp(prior.index[-1])

    def _ic_surface(
        self,
        leg_set: dict[str, float],
        expiry: str,
        spot: float,
        fill_time: pd.Timestamp,
        ticker: str,
    ) -> dict[str, dict[str, Any]]:
        """Real-CBBO ``role -> {bid, ask, mid, source, ts_used}`` for a condor.

        Resolves the real CBBO OPTION_QUOTE surface for all four ``IC_ROLES``
        at-or-before ``fill_time``, carrying the row's naive-UTC timestamp and
        provenance for the parity log.  A leg the quote source cannot price
        aborts the whole surface (``CbboQuoteMissingError``) — every leg must
        price from a real quote row or the composite cannot fill.
        """
        legs: list[tuple[str, float]] = []
        for role in IC_ROLES:
            kind = "call" if role in ("sc", "lc") else "put"
            legs.append((kind, float(leg_set[role])))
        frame = resolve_cbbo_option_snapshot(
            spot,
            pd.Timestamp(fill_time),
            expiry,
            legs,
            ticker=ticker,
            quote_source=self._ic_quote_source(),
        )
        surface: dict[str, dict[str, Any]] = {}
        for role in IC_ROLES:
            kind = "call" if role in ("sc", "lc") else "put"
            row = frame[
                (frame["option_kind"] == kind)
                & (frame["strike"] == float(leg_set[role]))
            ].iloc[0]
            surface[role] = {
                "bid": float(row.bid),
                "ask": float(row.ask),
                "mid": float(row.mid),
                "source": str(row.source),
                "ts_used": None if row.ts_used is None else pd.Timestamp(row.ts_used),
            }
        return surface

    # ── iron-condor entry (per-leg) ───────────────────────────────────────
    def _submit_ic_leg(
        self,
        order: Order,
        fill_time: pd.Timestamp,
        spot: float,
        *,
        cadence: str,
    ) -> Fill | None:
        """Execute one composite entry *leg* as a gated, single-leg fill.

        The order's ``addon_data`` marks ``kind="iron_condor"`` with its
        ``role`` in ``sc/lc/sp/lp`` and the shared ``leg_set``.  The full
        surface for the shared ``leg_set`` is resolved once, the reference
        entry credit is computed as ``min(mid_credit - max(0.01,
        IC_FILL_STEP_PCT x combo_spread), bid_credit)``, and the all-or-nothing
        entry gates run on that aggregate credit.  Because the verdict is a
        pure function of the shared ``leg_set`` + surface, every one of the
        four leg submissions reaches the same verdict; when it passes, THIS
        ``role``'s leg fills at its CBBO mid with the sell-slip-share
        convention (the slip above the mid credit folds onto the two sell legs,
        so the four fills sum to exactly the gate-tested credit) and runs
        through the single-leg Position machine.  The fill's ``addon_data`` is
        stamped with this role's raw quote row (bid/ask/mid + ts_used/source)
        for the settled trade log's parity columns.
        """
        assert isinstance(order.instrument, OptionInstrument)
        addon = order.addon_data or {}
        role = str(addon.get("role") or "")
        leg_set = self._ic_leg_set(order)
        if role not in IC_ROLES or set(leg_set) != set(IC_ROLES):
            return None
        expiry = order.instrument.expiration
        if expiry is None:
            return None
        underlying = getattr(order.instrument, "underlying", None)
        ticker = underlying.symbol if underlying is not None else "SPY"
        # Fill-time strike re-lock (``IC_RECENTER_AT_FILL``): the strategy's
        # leg proposal is snapped off its adjusted AM close, but fills price in
        # tradable space, so the geometry re-snaps around the tradable close of
        # the last bar completed before the fill stamp — the same raw anchor the
        # quote surface keys its rows on.  All four legs recompute the same
        # snapped ``leg_set`` from the shared anchor, so the per-leg gate stays
        # all-or-nothing and every position keys off the actual traded strike.
        recenter = bool(getattr(self._fill_config, "IC_RECENTER_AT_FILL", False))
        recenter_spot = spot
        if recenter:
            anchor = self._ic_entry_recenter_spot(fill_time)
            if anchor is None or anchor <= 0:
                return None
            recenter_spot = anchor
            increment = float(
                getattr(self._fill_config, "STRIKE_INCREMENT", 1.0) or 1.0
            )
            k_lp, k_sp, k_sc, k_lc = snap_ic_strikes(
                anchor,
                float(getattr(self._fill_config, "IC_OFFSET", 5.0)),
                float(getattr(self._fill_config, "IC_WING", 2.0)),
                increment,
            )
            leg_set = {"sc": k_sc, "lc": k_lc, "sp": k_sp, "lp": k_lp}
        try:
            surface = self._ic_surface(
                leg_set, expiry, recenter_spot, fill_time, ticker
            )
        except CbboQuoteMissingError:
            # All four legs must price from real CBBO quotes or the entry is
            # aborted — a live fill could not materialize either.  No synthetic
            # fallback surface exists.
            self._log.debug("IC-DROP [missing_leg_cbbo] at %s", fill_time)
            return None

        knobs = self._ic_knobs()
        mid_credit = (surface["sp"]["mid"] + surface["sc"]["mid"]) - (
            surface["lp"]["mid"] + surface["lc"]["mid"]
        )
        combo_spread = sum(surface[r]["ask"] - surface[r]["bid"] for r in IC_ROLES)
        entry_slip = max(0.01, knobs["fill_step_pct"] * combo_spread)
        bid_credit = (surface["sp"]["bid"] + surface["sc"]["bid"]) - (
            surface["lp"]["ask"] + surface["lc"]["ask"]
        )
        # The executable worst case (sell shorts at bid / buy wings at ask)
        # caps the mid-minus-slip credit — this is the fill credit all four
        # legs gate on, so they all agree and cross the gate together.
        credit = min(mid_credit - entry_slip, bid_credit)
        if credit <= 0.01:
            self._log.debug("IC-DROP [credit_too_thin] credit=%.4f", credit)
            return None
        # Net-credit floor: the reference subtracts its tiny entry fee before
        # the floor; a thin post-fee credit never opens.
        net_credit = credit - knobs["entry_fee_ps"]
        if net_credit < knobs["min_net_credit"]:
            self._log.debug(
                "IC-DROP [net_credit_floor] net=%.4f < %.4f",
                net_credit,
                knobs["min_net_credit"],
            )
            return None
        # Credit band: reject too-thin and too-rich condors deterministically.
        if knobs["min_credit"] > 0 and credit < knobs["min_credit"]:
            self._log.debug(
                "IC-DROP [credit_too_low] credit=%.4f < %.4f",
                credit,
                knobs["min_credit"],
            )
            return None
        if knobs["max_credit"] > 0 and credit > knobs["max_credit"]:
            self._log.debug(
                "IC-DROP [credit_too_high] credit=%.4f > %.4f",
                credit,
                knobs["max_credit"],
            )
            return None
        # Spread-to-credit ratio cap: an illiquid surface never fills.
        if credit > 0 and combo_spread / credit > knobs["max_spread_pct"]:
            self._log.debug(
                "IC-DROP [spread_too_wide] spread=%.0f%% credit=%.4f",
                combo_spread / credit * 100.0,
                credit,
            )
            return None

        # Price THIS leg at mid; the combined slip above the mid credit
        # (``mid_credit - credit``) is shared equally by the two sell legs so
        # the four fills sum to exactly the gate-tested credit.
        sell_slip = (mid_credit - credit) / 2.0
        price = surface[role]["mid"] - (sell_slip if order.side is Side.SELL else 0.0)
        if price < 0:
            return None
        quote_row = dict(surface[role])
        # When re-centered the leg trades the snapped strike, so the fill (and
        # the Position it opens) must carry that strike's instrument and symbol.
        inst = order.instrument
        if recenter:
            kind = inst.option_kind
            if kind is None:
                return None
            strike = float(leg_set[role])
            inst = OptionInstrument(
                symbol=f"{'C' if kind is OptionKind.CALL else 'P'}{int(strike)}",
                venue=order.venue,
                underlying=underlying,
                strike=strike,
                expiration=expiry,
                option_kind=kind,
            )
        fill = Fill(
            venue=order.venue,
            symbol=inst.symbol,
            side=order.side,
            qty=float(order.quantity),
            price=float(price),
            strategy=order.strategy,
            instrument=inst,
            timestamp=fill_time,
            addon_data={**dict(addon), "leg_set": leg_set, "quote": quote_row},
        )
        return self._apply_fill(order, fill)

    def _option_fill_price(
        self, order: Order, fill_time: pd.Timestamp, spot: float
    ) -> float | None:
        """Real CBBO mid fill price for a single standalone option-leg *order*.

        Any order whose instrument is an ``OptionInstrument`` but that does not
        carry a composite ``addon_data`` identity is priced from the CBBO quote
        surface for that one leg. ``None`` when the leg is not an option, no
        quote source is available, or no usable at-or-before quote row exists —
        the caller then falls back to the plain tradable-close path / reports
        no fill.  This keeps real-CBBO fill pricing on the venue without any
        composite-order type.
        """
        inst = order.instrument
        if not isinstance(inst, OptionInstrument):
            return None
        expiry = inst.expiration
        kind = inst.option_kind
        strike = inst.strike
        if expiry is None or kind is None or strike is None:
            return None
        ticker = ""
        underlying = getattr(inst, "underlying", None)
        if underlying is not None:
            ticker = str(getattr(underlying, "symbol", ""))
        try:
            frame = resolve_cbbo_option_snapshot(
                spot,
                fill_time,
                expiry,
                [(kind.value, float(strike))],
                ticker=ticker,
                quote_source=self._ic_quote_source(),
            )
        except CbboQuoteMissingError:
            return None
        if frame is None or frame.empty:
            return None
        mid = float(frame.iloc[0]["mid"])
        return mid if mid and mid > 0 else None

    # ── entry/exit fill simulation (typed-order seam) ────────────────────
    def submit(
        self,
        order: Order,
        *,
        now: pd.Timestamp | None = None,
        cadence: str | None = None,
        reference_price: float | None = None,
    ) -> Fill | None:
        """Simulate a fill for *order*, or ``None`` when it cannot fill.

        Two pricing paths share one seam. With a tick timestamp (*now*), the
        fill is priced on the tradable (raw) close of the first closed bar at/
        after the fill clock ``T+I+DATA_DELAY`` (``calculate_fill_time``) — the
        author body ran on adjusted bars while execution is in tradable space.
        A composite entry leg (``addon_data["kind"] == "iron_condor"``) forks to
        ``_submit_ic_leg`` for the gated, mid-priced composite fill; a plain
        option leg prices from its own real CBBO mid. Without a clock (direct
        seam calls), the fill prices at the injected ``price_source`` with the
        same limit-crossing rule.  An order with no resolvable positive price
        (or an unfilled limit) reports ``None``; an opening order spins up a
        Position in the portfolio, an opposing order closes/reduces it and
        settles a trade-log entry when the position closes.  ``reference_price``
        is accepted for shared-loop parity with the live client and unused here.
        """
        # Qty floor aligned with the live seam: any positive quantity fills
        # (fractional shares included); a non-positive magnitude is rejected
        # here (the Order boundary already rejects negative / non-finite
        # quantities upstream).
        if float(order.quantity) <= 0:
            self._log.warning(
                "[%s] order %s has qty %s <= 0 — skipped",
                order.strategy,
                order.instrument.symbol,
                order.quantity,
            )
            return None
        now_ts = pd.Timestamp(now) if now is not None else None
        if now_ts is not None:
            fill_config = self._fill_config
            if fill_config is None:
                return None  # pricing a tick fill requires the strategy config
            cadence = cadence or self._cadence or "1h"
            fill_time = calculate_fill_time(now_ts, cadence, self._data_delay())
            df_entry = self._slice_manage(start=fill_time)
            if df_entry.empty:
                return None
            try:
                raw_market = tradable_close_at(df_entry.iloc[0])
            except KeyError:
                # A manage frame without a tradable-close column cannot price
                # the fill — skip loudly instead of crashing the run.
                self._log.warning(
                    "[%s] manage frame lacks a tradable close for %s — skipping fill",
                    order.strategy,
                    order.instrument.symbol,
                )
                return None
            if raw_market <= 0:
                return None
            if isinstance(order.instrument, OptionInstrument):
                if (order.addon_data or {}).get("kind") == "iron_condor":
                    # The entry fill clock anchors on the decision bar (see
                    # ``_ic_signal_bar_ts``), so the surface resolves at the
                    # reference 10:15 ET stamp instead of a full interval late.
                    signal_ts = self._ic_signal_bar_ts(now_ts, cadence)
                    anchor = signal_ts if signal_ts is not None else now_ts
                    fill_time = calculate_fill_time(anchor, cadence, self._data_delay())
                    df_entry = self._slice_manage(start=fill_time)
                    if df_entry.empty:
                        return None
                    raw_market = tradable_close_at(df_entry.iloc[0])
                    if raw_market is None or raw_market <= 0:
                        return None
                    return self._submit_ic_leg(
                        order, fill_time, raw_market, cadence=cadence
                    )
                # A standalone option leg always prices from the real CBBO
                # surface; a leg the quote source cannot price aborts (no
                # underlying-close fallback — an option is not its underlying).
                fill_price = self._option_fill_price(order, fill_time, raw_market)
                if fill_price is None or fill_price <= 0:
                    return None
            else:
                direction = 1 if order.side is Side.BUY else -1
                market = apply_slippage(
                    fill_config, raw_market, direction, is_entry=True
                )
                fill_price = self._resolve_fill_price(order, market)
                if fill_price is None or fill_price <= 0:
                    return None
            fill = Fill(
                venue=order.venue,
                symbol=order.instrument.symbol,
                side=order.side,
                qty=float(order.quantity),
                price=float(fill_price),
                strategy=order.strategy,
                instrument=order.instrument,
                timestamp=fill_time,
                addon_data=dict(order.addon_data or {}),
            )
            return self._apply_fill(order, fill)

        # Direct seam calls without a tick clock: price from the injected
        # source (tests / ad-hoc venues) with the same limit-crossing rule,
        # then the shared apply/ledger path (same as the tick branch above).
        raw_market = self._price_source(order)
        if raw_market is None or float(raw_market) <= 0:
            return None
        fill_price = self._resolve_fill_price(order, float(raw_market))
        if fill_price is None or fill_price <= 0:
            return None
        fill = Fill(
            venue=order.venue,
            symbol=order.instrument.symbol,
            side=order.side,
            qty=float(order.quantity),
            price=fill_price,
            strategy=order.strategy,
            instrument=order.instrument,
            addon_data=dict(order.addon_data or {}),
        )
        return self._apply_fill(order, fill)

    def _resolve_fill_price(self, order: Order, market: float) -> float | None:
        """Fill at *market* only when a limit order's limit is crossed."""
        if order.price_type is OrderPriceType.MARKET or order.price is None:
            return market
        if order.side.value == "BUY" and market <= float(order.price):
            return market
        if order.side.value == "SELL" and market >= float(order.price):
            return market
        return None

    def _apply_fill(self, order: Order, fill: Fill) -> Fill | None:
        """Apply *fill* to the portfolio and book its realized PnL.

        Every applied fill books its realized dollar PnL immediately via
        ``Instrument.pnl`` (multiplier-inclusive): an opening fill realizes
        nothing, a partial reduction realizes on the reduced quantity, and a
        full close realizes on the whole prior quantity (an overshooting fill
        closes the prior quantity and leaves the residual for a fresh flipped
        position). Every realized portion is logged to ``trade_log`` (partial
        reductions included) so the trade-log PnL sums match ``running_equity``
        — the equity curve recomputes realized PnL from ``trade_log``.
        Returns the applied fill, or ``None`` when no portfolio is attached
        (nothing can be applied).
        """
        if self.portfolio is None:
            return None
        # The portfolio keys off the FILL's instrument (a re-centered composite
        # leg fills a different strike than the submitted order proposes).
        key = fill.key
        existing = self.portfolio.position(*key)
        if existing is None:
            # Opening fill: no prior position, nothing realized to book.
            self.portfolio.apply_fill(fill)
            return fill

        # Pre-close facts captured before the fill mutates the position. The
        # position object is reused (or moved to the closed ledger), so these
        # reflect the state this fill closes against.
        basis = existing.avg_price
        direction = existing.direction
        qty_before = existing.qty
        entry_time = existing.entry_time
        signal = existing.signal
        # The opposing portion of this fill is what actually closes; a
        # same-direction fill (adding to the position) realizes nothing.
        opposing = fill.delta * existing.signed_qty < 0
        closed_qty = min(abs(fill.delta), qty_before) if opposing else 0.0

        if closed_qty > 0:
            # Realize before mutating the portfolio: Instrument.pnl (and the
            # multiplier it needs) is validated up front, so a PnL failure
            # (e.g. a default/reconstructed instrument without a multiplier)
            # leaves the account, running_equity, and trade_log all unchanged
            # instead of applying the fill and then aborting mid-bookkeeping.
            pnl = order.instrument.pnl(basis, float(fill.price), closed_qty, direction)
            self._running_equity += pnl
            # Log every realized portion (partial or full): keeping trade_log
            # in step with running_equity's realized PnL so reported equity
            # (recomputed from trade_log) does not understate partial exits.
            self._settle_trade(
                order,
                fill,
                entry_time,
                basis,
                closed_qty,
                direction,
                signal,
                pnl,
                forced=bool(order.tag == "Force_Close"),
            )
        self.portfolio.apply_fill(fill)
        return fill

    def _settle_trade(
        self,
        order: Order,
        fill: Fill,
        entry_time: pd.Timestamp | None,
        basis: float,
        closed_qty: float,
        direction: int,
        signal: str,
        pnl: float,
        *,
        forced: bool,
    ) -> None:
        """Append one trade-log entry for a realized position portion.

        A partial reduction and a full close are each logged with their
        realized quantity and exit timestamp, so ``trade_log`` sums agree with
        ``running_equity``'s realized PnL. The dollar PnL was already booked
        into ``running_equity`` at apply time; this entry records the same
        number (computed via ``Instrument.pnl``, honoring the multiplier) plus
        the entry/exit facts the metrics layer reads.
        """
        if closed_qty <= 0:
            return
        exit_time = pd.Timestamp(fill.timestamp)
        reason = str(order.tag or ("Force_Close" if forced else "Signal"))
        if entry_time is not None:
            duration_minutes = (
                exit_time - pd.Timestamp(entry_time)
            ).total_seconds() / 60.0
        else:
            # Untimestamped seam (direct submit without a tick clock): the
            # fill carries no clock, so the holding duration is not defined.
            duration_minutes = float("nan")
        trade = {
            "EntryTime": entry_time,
            "ExitTime": exit_time,
            "Signal": signal,
            "Direction": direction,
            "EntryPrice": float(basis),
            "ExitPrice": float(fill.price),
            "Contracts": closed_qty,
            "PnL": pnl,
            "DurationMinutes": duration_minutes,
            "Reason": reason,
            "Confidence": 0.0,
        }
        self.trade_log.append(trade)
        self._update_reason_stats(trade)

    # ── iron-condor groups (derived from open-position addon_data) ─────────
    def _ic_groups(self) -> list[dict[str, Position]]:
        """Complete per-leg condor groups among the open positions.

        A group is the four ``IC_ROLES`` positions that share one
        ``addon_data["group_tag"]`` and mark ``kind="iron_condor"``.  Incomplete
        groups (fewer than four legs open) are excluded so a partially closed
        condor is never re-exited or re-settled.
        """
        if self.portfolio is None:
            return []
        by_tag: dict[str, dict[str, Position]] = {}
        for pos in self.portfolio.open_positions():
            addon = pos.addon_data or {}
            role = str(addon.get("role") or "")
            if addon.get("kind") != "iron_condor" or role not in IC_ROLES:
                continue
            tag = str(addon.get("group_tag") or f"solo:{pos.key}")
            by_tag.setdefault(tag, {})[role] = pos
        return [g for g in by_tag.values() if set(g) == set(IC_ROLES)]

    def _group_prime(self, group: dict[str, Position]) -> tuple[str, str]:
        """``(expiry, underlying_symbol)`` shared by a condor group's legs."""
        inst = _leg_opt(group[IC_ROLES[0]])
        expiry = str(inst.expiration)
        underlying = getattr(inst, "underlying", None)
        ticker = underlying.symbol if underlying is not None else "SPY"
        return expiry, ticker

    def _group_entry_net_credit(self, group: dict[str, Position]) -> float:
        """Per-contract net credit collected at entry across the four legs.

        Recomputes the aggregate from the legs' entry fills (``entry_price``),
        so it stays correct even after the entry quote rows are long gone:
        sell legs' premiums minus buy wings' premiums.
        """
        return (group["sp"].entry_price + group["sc"].entry_price) - (
            group["lp"].entry_price + group["lc"].entry_price
        )

    def _group_entry_combo(self, group: dict[str, Position]) -> float:
        """Combo spread at entry, summed over the quoted leg surfaces."""
        total = 0.0
        for role in IC_ROLES:
            q = (group[role].addon_data or {}).get("quote")
            if q and q.get("bid") is not None and q.get("ask") is not None:
                total += float(q["ask"]) - float(q["bid"])
        return total

    def _group_surface(
        self, group: dict[str, Position], fill_time: pd.Timestamp
    ) -> dict[str, dict[str, float]] | None:
        """Real-CBBO surface for a group's four legs at *fill_time*, or ``None``.

        Returns ``role -> {bid, ask, mid}`` when every leg prices from a real
        quote row at-or-before the stamp; ``None`` when any leg is a miss, in
        which case the caller defers the close (the condor rides on to its
        intrinsic expiry settlement).
        """
        expiry, ticker = self._group_prime(group)
        spot = self._ic_entry_recenter_spot(fill_time)
        if spot is None:
            return None
        legs = [
            (
                _leg_kind(group[r]),
                _leg_strike(group[r]),
            )
            for r in IC_ROLES
        ]
        try:
            frame = resolve_cbbo_option_snapshot(
                spot,
                pd.Timestamp(fill_time),
                expiry,
                legs,
                ticker=ticker,
                quote_source=self._ic_quote_source(),
            )
        except CbboQuoteMissingError:
            return None
        surf: dict[str, dict[str, float]] = {}
        for role in IC_ROLES:
            pos = group[role]
            row = frame[
                (frame["option_kind"] == _leg_kind(pos))
                & (frame["strike"] == _leg_strike(pos))
            ].iloc[0]
            surf[role] = {
                "bid": float(row.bid),
                "ask": float(row.ask),
                "mid": float(row.mid),
            }
        return surf

    def _settle_marks(
        self, group: dict[str, Position], s_settle: float, knobs: dict[str, Any]
    ) -> dict[str, float]:
        """Per-leg intrinsic expiry marks against the settle spot *s_settle*.

        OTM legs mark to zero (worthless at expiry), in-the-money shorts mark
        at intrinsic, capped so a short's spread over its in-the-money long wing
        never exceeds the wing (the defined-risk max loss).  With
        ``IC_ALPACA_SELLOUT`` on, an OTM short settles at exactly zero (no
        assignable deliverable); with it off, a near-pin short holds the legacy
        residual floor instead.
        """
        wing = float(knobs.get("wing", 2.0))
        pin_tol = float(knobs.get("pin_tolerance", 1.0))
        near_floor = float(knobs.get("near_pin_floor", 0.10))
        sellout = bool(knobs.get("alpaca_sellout", True))
        marks: dict[str, float] = {}
        for role in IC_ROLES:
            inst = _leg_opt(group[role])
            k = _leg_strike(group[role])
            iv: float
            dist_otm: float
            if inst.option_kind is OptionKind.PUT:
                iv = max(k - s_settle, 0.0)
                dist_otm = s_settle - k
            else:
                iv = max(s_settle - k, 0.0)
                dist_otm = k - s_settle
            if (
                not sellout
                and iv == 0.0
                and role in ("sp", "sc")
                and 0.0 < dist_otm < pin_tol
            ):
                # Legacy near-pin short (knob off): holds a small residual that
                # fades to zero at the tolerance instead of expiring clean.
                residual = near_floor * (1.0 - dist_otm / pin_tol)
                iv = min(max(near_floor * 0.5, residual), wing)
            marks[role] = iv
        # Wing-cap: an in-the-money short's spread over its long wing cannot
        # exceed the wing (the defined-risk max loss).
        if marks["sp"] - marks["lp"] > wing:
            marks["sp"] = marks["lp"] + wing
        if marks["sc"] - marks["lc"] > wing:
            marks["sc"] = marks["lc"] + wing
        return marks

    def _expiry_settlement_fills(
        self, group: dict[str, Position], fill_time: pd.Timestamp
    ) -> dict[str, Fill] | None:
        """Intrinsic expiry-settlement fills for a group at *fill_time*.

        ``s_settle`` is the tradable close of the last closed session bar
        stamped at-or-before ``fill_time`` (the expiry day's final bar on the
        EOD path).  Each leg marks at intrinsic against it; OTM legs expire
        worthless and at-risk ITM shorts are capped at their wing.  ``None``
        when no settle stamp resolves.
        """
        df = self._slice_manage(end=fill_time)
        if df.empty:
            return None
        s_settle = tradable_close_at(df.iloc[-1])
        if s_settle is None or s_settle <= 0:
            return None
        knobs = self._ic_knobs()
        marks = self._settle_marks(group, s_settle, knobs)
        fills: dict[str, Fill] = {}
        for role in IC_ROLES:
            pos = group[role]
            side = Side.BUY if pos.signed_qty < 0 else Side.SELL
            price = marks[role]
            if price < 0:
                return None
            fills[role] = Fill(
                venue=pos.venue,
                symbol=pos.symbol,
                side=side,
                qty=float(abs(pos.signed_qty)),
                price=float(price),
                strategy=pos.strategy,
                timestamp=fill_time,
            )
        return fills

    def _intraday_exit_fills(
        self, group: dict[str, Position], fill_time: pd.Timestamp
    ) -> dict[str, Fill] | None:
        """CBBO mid +/-, combo-spread-slip intraday exit fills for a group.

        The four legs price at MID and the aggregate close debit is
        ``max(mid_debit + combo_slip, ask_debit)`` where ``combo_slip`` is
        ``max(0.02, IC_EXIT_SLIP_MULT x IC_FILL_STEP_PCT x slip_base)``
        (champion: 10% of the exit combo spread, never below $0.02, falling
        back to the entry combo spread / premium magnitude when the exit surface
        has no spread) and ``ask_debit`` is the worst-case executable debit
        (asks of the two shorts minus bids of the two wings).  The slip above
        the mid debit folds onto the two buy-to-close shorts equally; wings
        stay at mid, so the per-leg decomposition sums to the reference's
        composite close debit.  Legs must all price from real CBBO quote rows
        at-or-before the stamp; when the quote source cannot price a leg the close is
        deferred (``None``) so the condor rides on to intrinsic settlement.
        """
        surf = self._group_surface(group, fill_time)
        if surf is None:
            return None
        knobs = self._ic_knobs()
        mid_debit = (surf["sp"]["mid"] + surf["sc"]["mid"]) - (
            surf["lp"]["mid"] + surf["lc"]["mid"]
        )
        exit_combo = sum(surf[r]["ask"] - surf[r]["bid"] for r in IC_ROLES)
        entry_combo = self._group_entry_combo(group)
        ask_debit = (surf["sp"]["ask"] + surf["sc"]["ask"]) - (
            surf["lp"]["bid"] + surf["lc"]["bid"]
        )
        slip_base = (
            exit_combo
            if exit_combo > 0
            else entry_combo
            if entry_combo > 0
            else max(abs(self._group_entry_net_credit(group)), abs(mid_debit))
        )
        combo_slip = max(
            0.02, knobs["exit_slip_mult"] * knobs["fill_step_pct"] * slip_base
        )
        filled = mid_debit + combo_slip
        close_debit = max(filled, ask_debit) if knobs["ask_debit_exit"] else filled
        short_slip = (close_debit - mid_debit) / 2.0
        fills: dict[str, Fill] = {}
        for role in IC_ROLES:
            pos = group[role]
            side = Side.BUY if pos.signed_qty < 0 else Side.SELL
            price = surf[role]["mid"] + (short_slip if side is Side.BUY else 0.0)
            if price < 0:
                return None
            fills[role] = Fill(
                venue=pos.venue,
                symbol=pos.symbol,
                side=side,
                qty=float(abs(pos.signed_qty)),
                price=float(price),
                strategy=pos.strategy,
                timestamp=fill_time,
            )
        return fills

    def _exit_group_fills(
        self,
        group: dict[str, Position],
        fill_time: pd.Timestamp,
        *,
        settle: bool = False,
    ) -> dict[str, Fill] | None:
        """Building-block closing fills for a group, then fold the exit fee on.

        ``settle=True`` selects the intrinsic expiry-settlement exit (EOD /
        end-of-run / force-close); ``False`` uses the exit-time CBBO mid +
        combo-slip convention.  Either way the single aggregate exit commission
        (``2 x 4 x IC_COMM_PER_LEG`` per contract) is folded half onto each
        buy-to-close short leg so per-leg bookkeeping stays pure while the
        realized debit carries exactly the reference's fee.
        """
        fills = (
            self._expiry_settlement_fills(group, fill_time)
            if settle
            else self._intraday_exit_fills(group, fill_time)
        )
        if fills is None:
            return None
        knobs = self._ic_knobs()
        comm_ps_short = knobs["exit_commission_ps"] / 2.0
        for role in IC_ROLES:
            f = fills[role]
            if f.side is Side.BUY:
                fills[role] = replace(f, price=float(f.price) + comm_ps_short)
        return fills

    def _expiry_sellout_scan(self, group: dict[str, Position]) -> tuple | None:
        """Expiry-day sellout info, or ``None`` when no short is at risk.

        Alpaca policy ("Options Expiration & 0 DTE FAQ"): at the contract-type
        sellout onset (3:45 PM ET for broad ETFs like SPY) a still-open short
        whose strike is within ``IC_SELLOUT_ATM_PCT`` (0.5%) of the underlying —
        slightly ITM or OTM — is liquidated when the account cannot fund
        exercise/assignment; the backtest condor account is always
        under-funded for a full 100-share delivery, so the funding gate is
        folded in (documented in ``_alpaca_sellout_fills``).  Per the
        credit-spread rule a long wing is sold alongside its short only when
        the wing is also in-band (else it is left to expire at zero).  Returns
        ``(check_ts, s_check, s_settle, roles)``: ``check_ts`` the onset stamp
        (sellout fill time), ``s_check`` the tradable close there, ``s_settle``
        the day's final-bar close, ``roles`` the in-band legs to liquidate.
        ``None`` means no short is in-band -> the group settles at intrinsic on
        its final bar.
        """
        knobs = self._ic_knobs()
        if not knobs.get("alpaca_sellout", True):
            return None
        expiry = str(_leg_opt(group[IC_ROLES[0]]).expiration)
        day_start = pd.Timestamp(f"{expiry} 00:00:00")
        bars = self._slice_manage(start=day_start, end=day_start + pd.Timedelta(days=1))
        if bars is None or bars.empty:
            return None
        settle_ts = pd.Timestamp(bars.index[-1])
        s_settle = tradable_close_at(bars.iloc[-1])
        if s_settle is None or s_settle <= 0:
            return None
        # The snapshot that decides the band is the sellout onset bar: the
        # configured ET onset (3:45 PM ET for broad ETFs) converted to naive-UTC
        # in the sanctioned time helper, so no tz handling leaks into the venue
        # decision path.  The last bar at/before that stamp closes the tradable
        # snapshot Alpaca prices against; with no bar on/after the onset (e.g. a
        # truncated manage frame in tests) fall back to the day's final bar.
        onset_utc = et_wall_to_utc_naive(
            pd.Timestamp(day_start).date(),
            int(knobs["sellout_hour"]),
            int(knobs["sellout_minute"]),
        )
        before = bars[bars.index <= onset_utc]
        check_ts = before.index[-1] if not before.empty else settle_ts
        s_check = tradable_close_at(bars.loc[check_ts:])
        if s_check is None or s_check <= 0:
            return None
        spot = float(s_check)
        pct = float(knobs["sellout_atm_pct"])
        roles: list[str] = []
        # Alpaca trigger: |spot - strike| <= 0.5% x spot (slightly ITM or OTM).
        # The short put is at risk when spot sits at/near or below its strike;
        # the short call when spot sits at/near or above its strike — the band
        # is symmetric so a single |spot - K| distance test covers both.
        k_sp = _leg_strike(group["sp"])
        k_sc = _leg_strike(group["sc"])
        if abs(spot - k_sp) <= pct * spot:
            roles.append("sp")
            if abs(spot - _leg_strike(group["lp"])) <= pct * spot:
                roles.append("lp")
        if abs(spot - k_sc) <= pct * spot:
            roles.append("sc")
            if abs(spot - _leg_strike(group["lc"])) <= pct * spot:
                roles.append("lc")
        if not roles:
            return None
        return (pd.Timestamp(check_ts), float(s_check), float(s_settle), roles)

    def _alpaca_sellout_fills(
        self,
        group: dict[str, Position],
        s_settle: float,
        check_ts: pd.Timestamp,
        roles: list[str],
    ) -> dict[str, Fill] | None:
        """Expiration auto-liquidation fills for one condor at the breach stamp.

        The breached short is bought back and, when its long wing is in the
        liquidated set, the wing is sold — both at the marketable CBBO side
        (ask to buy a short, bid to sell a wing), the executable convention of
        a broker auto-liquidation market order, with an intrinsic + time-value
        fallback when no CBBO row prices the stamp.  Legs never breached keep
        their expiry settlement marks at the day's final close.  All four fills
        close the group at the first-breach stamp.
        """
        knobs = self._ic_knobs()
        marks: dict[str, float] = self._settle_marks(group, s_settle, knobs)
        # Only the breached legs are liquidated into the market: the surface is
        # resolved for that subset alone (the surface is all-or-nothing across
        # the legs it is asked for; the OTM legs that will simply expire must
        # not be required to carry a quote).
        liquidated = [
            (
                _leg_kind(group[r]),
                _leg_strike(group[r]),
            )
            for r in roles
        ]
        _, ticker = self._group_prime(group)
        surf: dict[str, dict[str, float]] = {}
        try:
            frame = resolve_cbbo_option_snapshot(
                float(s_settle),
                pd.Timestamp(check_ts),
                str(_leg_opt(group[IC_ROLES[0]]).expiration),
                liquidated,
                ticker=ticker,
                quote_source=self._ic_quote_source(),
            )
        except CbboQuoteMissingError:
            frame = None
        if frame is not None and not frame.empty:
            for role in roles:
                pos = group[role]
                row = frame[
                    (frame["option_kind"] == _leg_kind(pos))
                    & (frame["strike"] == _leg_strike(pos))
                ]
                if not row.empty:
                    row = row.iloc[0]
                    surf[role] = {
                        "bid": float(row.bid),
                        "ask": float(row.ask),
                        "mid": float(row.mid),
                    }
        tv_floor = float(knobs.get("sellout_tv_floor", 0.15))
        for role in roles:
            pos = group[role]
            k = _leg_strike(pos)
            kind = _leg_kind(pos)
            liquidated_short = role in ("sp", "sc")
            if role in surf:
                price = surf[role]["ask"] if liquidated_short else surf[role]["bid"]
            else:
                iv = max(k - s_settle, 0.0) if kind == "put" else max(s_settle - k, 0.0)
                price = iv + max(tv_floor, 0.15 * iv) if liquidated_short else iv
            marks[role] = float(price)
        fills: dict[str, Fill] = {}
        for role in IC_ROLES:
            pos = group[role]
            side = Side.BUY if pos.signed_qty < 0 else Side.SELL
            price = float(marks[role])
            if price < 0:
                return None
            fills[role] = Fill(
                venue=pos.venue,
                symbol=pos.symbol,
                side=side,
                qty=float(abs(pos.signed_qty)),
                price=price,
                strategy=pos.strategy,
                # Alpaca tags its expiration-day auto-liquidation orders with
                # this source; it is carried through the fill so the settled
                # trade log can distinguish a sellout close from a strategy
                # exit (parity/replay hook).
                addon_data={"source": "alpaca::auto_liquidate"},
                timestamp=pd.Timestamp(check_ts),
            )
        return fills

    def _try_alpaca_sellout(
        self, group: dict[str, Position], now_ts: pd.Timestamp
    ) -> bool:
        """Run the expiration auto-liquidation, or return ``False``.

        Gate: ``IC_ALPACA_SELLOUT`` on and the expiry-day scan found a short
        strike in the near-the-money band (see ``_expiry_sellout_scan``).  On
        fire the group closes at the sellout onset stamp tagged
        ``Alpaca_Sellout``; otherwise it is left open to settle at
        intrinsic on the final bar.

        The buying-power gate is folded in because a short condor's legs deliver
        100 shares each: any account that opened the wing-collateral-sized
        position is under-funded for a full 100-share exercise/assignment, so a
        near-the-money short is always liquidated rather than assigned.  A
        documented per-account funding knot would key this off margin-call
        state instead.
        """
        scan = self._expiry_sellout_scan(group)
        if scan is None:
            return False
        check_ts, _s_check, s_settle, roles = scan
        return self._apply_group_close(
            group,
            pd.Timestamp(check_ts),
            fills_fn=lambda g, t: self._alpaca_sellout_fills(
                g, s_settle, check_ts, roles
            ),
            reason="Alpaca_Sellout",
        )

    def _apply_group_close(
        self,
        group: dict[str, Position],
        fill_time: pd.Timestamp,
        *,
        settle: bool = False,
        fills_fn: Callable | None = None,
        reason: str = "",
    ) -> bool:
        """Close a condor group, settle one trade row; ``True`` when closed.

        Applies the four per-leg closing fills through the existing
        ``Portfolio.apply_fill`` path; when every leg actually closes (all
        consumed by opposing fills), one realized trade per closed condor is
        settled with the reference columns and ``running_equity`` is credited.
        ``settle=True`` selects the intrinsic expiry-settlement exit; ``False``
        the exit-time CBBO mid + combo-slip clock; ``fills_fn`` overrides the
        fills builder (e.g. the expiration auto-liquidation pass); ``reason``
        names the exit (proximity / max_hold / expiry_eod / Alpaca_Sellout /
        Force_Close).
        """
        if self.portfolio is None:
            return False
        fills = (
            fills_fn(group, fill_time)
            if fills_fn is not None
            else self._exit_group_fills(group, fill_time, settle=settle)
        )
        if fills is None:
            return False
        # Contract count is read from the still-open leg positions BEFORE the
        # closing fills below zero them out (a full close consumes the whole
        # signed quantity, so reading it afterwards would always yield zero).
        contracts = float(abs(group["sp"].signed_qty) or 1.0)
        for role in IC_ROLES:
            self.portfolio.apply_fill(fills[role])
        # All four legs must be fully closed for the condor to settle as one row.
        for role in IC_ROLES:
            pos = group[role]
            if self.portfolio.position(pos.venue, pos.symbol) is not None:
                return False
        # Per-contract realized PnL across the four legs (sell legs gain when
        # bought back below entry, buy wings when sold above entry).
        realized_pc = sum(
            (pos.entry_price - fills[r].price)
            if r in ("sp", "sc")
            else (fills[r].price - pos.entry_price)
            for r, pos in group.items()
        )
        net_credit = self._group_entry_net_credit(group)
        entry_time = min(
            pd.Timestamp(pos.entry_time)
            for pos in group.values()
            if pos.entry_time is not None
        )
        exit_time = pd.Timestamp(fill_time)
        self._running_equity += realized_pc * contracts
        strikes = {role: _leg_strike(group[role]) for role in IC_ROLES}
        trade: dict[str, Any] = {
            "EntryTime": entry_time,
            "ExitTime": exit_time,
            "Signal": "SELL_IC",
            "Direction": -1,
            # EntryPrice / ExitPrice / PnL / Contracts are all per-contract
            # (per-share premium); dollar display multiplies by $100 x contracts.
            "EntryPrice": net_credit,
            "Contracts": contracts,
            "ExitPrice": net_credit - realized_pc,
            "PnL": realized_pc,
            "DurationMinutes": (exit_time - entry_time).total_seconds() / 60.0,
            "Reason": reason,
            "Confidence": 0.0,
            # Parity columns: the four traded strikes and each leg's raw entry
            # bid/ask/mid + quote row provenance from the stamped addon_data.
            "K_SP": strikes["sp"],
            "K_SC": strikes["sc"],
            "K_LP": strikes["lp"],
            "K_LC": strikes["lc"],
        }
        for role in ("sp", "sc", "lp", "lc"):
            suffix = role.upper()
            q = (group[role].addon_data or {}).get("quote") or {}
            trade[f"EntryBid_{suffix}"] = (
                float(q["bid"]) if q.get("bid") is not None else float("nan")
            )
            trade[f"EntryAsk_{suffix}"] = (
                float(q["ask"]) if q.get("ask") is not None else float("nan")
            )
            trade[f"EntryMid_{suffix}"] = (
                float(q["mid"]) if q.get("mid") is not None else float("nan")
            )
            ts = q.get("ts_used")
            trade[f"EntryBarTS_{suffix}"] = None if ts is None else str(ts)
            trade[f"EntrySource_{suffix}"] = q.get("source")
        self.trade_log.append(trade)
        self._update_reason_stats(trade)
        return True

    def manage_groups(
        self,
        *,
        now: pd.Timestamp | None = None,
        cadence: str = "15m",
        eod: bool = False,
    ) -> list[str]:
        """Venue-owned manage/settlement for open condor groups.

        Runs off the venue's own tradable manage frame (the strategy never
        emits exit orders — it has no need of the underlying spot). A group is
        closed when the underlying close is within ``IC_PROXIMITY`` of a short
        strike, or when held past ``IC_MAX_HOLD_MINUTES``. With ``eod=True`` a
        same-day-expiry group is also settled at its expiry day's final
        session bar: the expiration auto-liquidation runs first, else the
        intrinsic EOD close. Returns the exchanged group tags.
        """
        if self.portfolio is None:
            return []
        cfg = self._fill_config
        proximity = float(getattr(cfg, "IC_PROXIMITY", 0.50))
        max_hold_m = float(getattr(cfg, "IC_MAX_HOLD_MINUTES", 360.0))
        if not isinstance(self.df_manage, pd.DataFrame) or self.df_manage.empty:
            return []
        now_ts = (
            pd.Timestamp(now)
            if now is not None
            else pd.Timestamp(self.df_manage.index[-1])
        )
        spot = self._ic_underlying_spot(now_ts)
        eod_of_day = eod and is_session_eod_bar_utc(now_ts, eod_hour=15, eod_minute=45)
        today = session_et_date(now_ts)
        exited: list[str] = []
        for group in self._ic_groups():
            tag = str(group[IC_ROLES[0]].addon_data.get("group_tag") or "")
            short_strikes = [_leg_strike(group[r]) for r in ("sc", "sp")]
            proximate = spot is not None and any(
                abs(spot - k) <= proximity for k in short_strikes
            )
            entry_ts = [
                pd.Timestamp(pos.entry_time)
                for pos in group.values()
                if pos.entry_time is not None
            ]
            held = (
                bool(entry_ts)
                and (now_ts - min(entry_ts)).total_seconds() / 60.0 >= max_hold_m
            )
            expiry = str(_leg_opt(group[IC_ROLES[0]]).expiration)
            expired_today = expiry == str(pd.Timestamp(today).date())
            if eod_of_day and expired_today:
                if self._try_alpaca_sellout(group, now_ts):
                    exited.append(tag)
                    continue
                settle_time = calculate_fill_time(now_ts, cadence, self._data_delay())
                if self._apply_group_close(
                    group, settle_time, settle=True, reason="expiry_eod"
                ):
                    exited.append(tag)
            elif (proximate or held) and self._apply_group_close(
                group,
                now_ts,
                settle=False,
                reason="proximity" if proximate else "max_hold",
            ):
                exited.append(tag)
        return exited

    def force_close_groups(self) -> int:
        """Force-close every open condor group at the last bar; returns count.

        Unlike a live manage exit, the end-of-run force-close prices at the
        last available bar directly (there is no future delayed bar to wait
        for), settling each group at INTRINSIC — so option legs close at their
        defined-risk expiry marks, never at the underlying's last close.
        """
        if self.portfolio is None or self.df_manage.empty:
            return 0
        fill_time = pd.Timestamp(self.df_manage.index[-1])
        count = 0
        for group in self._ic_groups():
            if self._apply_group_close(
                group, fill_time, settle=True, reason="Force_Close"
            ):
                count += 1
        return count

    def _force_close(self, position: Position) -> None:
        """Close one open position at the last available tradable bar."""
        if self.df_manage.empty or self.portfolio is None:
            return
        instrument = position.instrument or self._instrument_for_symbol(position.symbol)
        if instrument is None:
            return
        direction = int(position.direction or 1)
        side = Side.SELL if direction > 0 else Side.BUY
        order = make_order(
            instrument,
            side,
            float(position.qty or 0.0),
            tag="Force_Close",
            strategy=position.strategy,
        )
        if order.quantity <= 0:
            return
        fill_config = self._fill_config
        if fill_config is None:
            return
        exit_row = self.df_manage.iloc[-1]
        exit_time = pd.Timestamp(exit_row.name)
        try:
            raw_market = tradable_close_at(exit_row)
        except KeyError:
            # A malformed manage frame (no Raw_Close/Close column) cannot price
            # the forced close — keep the position open and skip loudly instead
            # of crashing the end-of-run sweep.
            self._log.warning(
                "[%s] manage frame lacks a tradable close — skipping forced close "
                "of %s",
                order.strategy,
                position.symbol,
            )
            return
        if isinstance(instrument, OptionInstrument):
            # An option leg always prices a close from the real CBBO surface; a
            # leg the quote source cannot price at this exit stamp is left open (an
            # option is not its underlying, so no underlying-close fallback).
            fill_price = self._option_fill_price(order, exit_time, raw_market or 0.0)
        else:
            side_dir = 1 if side is Side.BUY else -1
            market = apply_slippage(fill_config, raw_market, side_dir, is_entry=False)
            fill_price = self._resolve_fill_price(order, market)
        if fill_price is None or fill_price <= 0:
            return
        fill = Fill(
            venue=position.venue,
            symbol=position.symbol,
            side=side,
            qty=order.quantity,
            price=float(fill_price),
            strategy=order.strategy,
            instrument=instrument,
            timestamp=exit_time,
            addon_data=dict(order.addon_data or {}),
        )
        self._apply_fill(order, fill)

    def _instrument_for_symbol(self, symbol: str) -> Instrument | None:
        """Best-effort typed instrument for a symbol (venue-scoped)."""
        if not symbol:
            return None
        try:
            from quant.instruments import EquityInstrument  # noqa: PLC0415

            return EquityInstrument(symbol=symbol, venue=self.venue)
        except Exception:
            return None

    # ── End-of-run ─────────────────────────────────────────────────────────
    def force_close_remaining(self) -> None:
        """Force-close every active position at the end of the run.

        Condor groups close first at INTRINSIC settlement (never at the
        underlying's close); any remaining single-leg positions (equity or a
        standalone option) close through the single-leg force-close path, which
        still prices an option from real CBBO rather than the underlying.
        """
        if self.portfolio is None:
            return
        groups = self._ic_groups()
        covered: set[tuple[str, str]] = set()
        for g in groups:
            for role in IC_ROLES:
                covered.add((g[role].venue, g[role].symbol))
        if groups:
            n = self.force_close_groups()
            self._log.info(
                "Force-closing %d condor group(s) at intrinsic settlement.", n
            )
        open_positions = [
            p for p in self.portfolio.open_positions() if p.venue == self.venue
        ]
        pending = [p for p in open_positions if (p.venue, p.symbol) not in covered]
        if pending:
            for pos in list(pending):
                self._force_close(pos)
            self._log.info(
                "Force-closing %d remaining single-leg position(s).", len(pending)
            )

    # ── Shared helpers ─────────────────────────────────────────────────────
    def _slice_manage(
        self,
        start: str | pd.Timestamp | None = None,
        end: str | pd.Timestamp | None = None,
    ) -> pd.DataFrame:
        """Slice manage-resolution data for a time window."""
        if not isinstance(self.df_manage, pd.DataFrame) or self.df_manage.empty:
            return self.df_manage

        idx = self.df_manage.index

        if start is not None and end is not None:
            mask = (idx >= start) & (idx <= end)
        elif start is not None:
            mask = idx >= start
        elif end is not None:
            mask = idx <= end
        else:
            return self.df_manage
        return self.df_manage[mask]


class BacktestVenue(BaseVenue):
    """Deterministic backtest venue: ``is_open_at(now)`` uses only simulated input."""

    id = "backtest"

    def __init__(
        self,
        data_source: DataSourceProtocol | None = None,
        *,
        calendar: CalendarProtocol | None = None,
        execution_client: ExecutionClientProtocol | None = None,
        logger: logging.Logger | None = None,
        open_time: time = DEFAULT_OPEN,
        close_time: time = DEFAULT_CLOSE,
        force_close_before_minutes: int = 15,
    ) -> None:
        super().__init__(
            data_source,
            calendar=calendar,
            execution_client=execution_client,
            logger=logger,
            default_open=open_time,
            default_close=close_time,
            force_close_before_minutes=force_close_before_minutes,
            treat_no_calendar_as_closed=False,
        )

    def reconstruct_portfolio(self, now: object | None = None) -> Portfolio | None:
        """Surfaces the simulation ledger as the venue's account access.

        The backtest execution client holds the fill-driven simulation
        ``Portfolio``; the engine reads it through the venue (no engine-held
        portfolio) so live and backtest traverse the same account seam. Always
        returns the current ledger reference (fills mutate the same object).
        """
        ledger = getattr(self.execution_client, "portfolio", None)
        self.portfolio = ledger
        return ledger
