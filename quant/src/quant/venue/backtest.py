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
* the run-ledger surface fed by ``submit`` and the end-of-run ``force_close_remaining``,
  so fills price on closed tradable bars, honor the entry/exit timing rules,
  and record into the same ledger that ``Backtester.compute_equity_curve`` /
  ``calculate_performance_metrics`` read.

Option orders price from an injected ``QuoteSource``: a single option leg fills
at its real consolidated quote mid, never at its underlying's close. A
multi-leg (combo) order is not fillable by this plain client — it reports no
fill rather than partially filling an order whose whole-group semantics it
cannot honor; a strategy that needs combo execution supplies its own execution
client on top of this one. ``addon_data`` on an order is carried verbatim onto
the fills it produces so producers can tag their own records.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import time

import pandas as pd

from quant.data.options import (
    CbboQuoteMissingError,
    QuoteSource,
    resolve_option_quotes,
)
from quant.instruments.base import Instrument
from quant.instruments.option import OptionInstrument
from quant.order import Order, OrderPriceType, make_order
from quant.portfolio import Fill, Portfolio, Position, Side
from quant.utils.fills import apply_slippage, calculate_fill_time, tradable_close_at
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue.base import (
    DEFAULT_CLOSE,
    DEFAULT_OPEN,
    BaseVenue,
    CalendarProtocol,
    DataSourceProtocol,
    ExecutionClientProtocol,
)


def _slice_manage_frame(
    df_manage: pd.DataFrame,
    start: str | pd.Timestamp | None = None,
    end: str | pd.Timestamp | None = None,
) -> pd.DataFrame:
    """Slice the manage frame to a time window (whole frame when unbounded)."""
    if not isinstance(df_manage, pd.DataFrame) or df_manage.empty:
        return df_manage
    idx = df_manage.index
    if start is not None and end is not None:
        mask = (idx >= start) & (idx <= end)
    elif start is not None:
        mask = idx >= start
    elif end is not None:
        mask = idx <= end
    else:
        return df_manage
    return df_manage[mask]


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
    option fill (entry, intraday exit, force-close) reads the real two-sided
    quote-surface row for that leg at the fill stamp.  A leg the quote source
    cannot price aborts the fill — the caller decides whether to defer the
    close and settle the position later; a caller that supplies its own
    execution client owns that settlement policy.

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
        quote_source: QuoteSource | None = None,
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
        # Injected quote surface for option fill pricing.

        self._quote_source: QuoteSource | None = quote_source
        # Fill-clock cadence default (overridden per submission by the engine).
        self._cadence: str = "1h"

    @property
    def quote_source(self) -> QuoteSource | None:
        """The injected option-quote surface the fill path prices from.

        Readable by the strategy's fetch so the decision surface and the
        fill-time surface always come from the same source inside a hermetic run
        (also wired to the live venue).
        """
        return self._quote_source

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

    def _option_fill_price(self, order: Order, fill_time: pd.Timestamp) -> float | None:
        """Real quote mid for a single option-leg *order*, or ``None``.

        An ``OptionInstrument`` fills at the mid of its own two-sided quote at
        the fill stamp (never at its underlying's close). ``None`` when the
        instrument is not an option, no quote source is configured, or no usable
        at-or-before row exists — the caller then reports no fill.
        """
        inst = order.instrument
        if not isinstance(inst, OptionInstrument):
            return None
        if inst.expiration is None or inst.option_kind is None or inst.strike is None:
            return None
        try:
            quote = resolve_option_quotes(
                [inst], fill_time, quote_source=self._quote_source
            )[inst]
        except CbboQuoteMissingError:
            return None
        return quote.mid if quote.mid > 0 else None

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
        An option leg prices from its own real consolidated quote mid instead
        of the underlying close. Without a clock (direct seam calls), the fill
        prices at the injected ``price_source`` with the same limit-crossing
        rule.  An order with no resolvable positive price (or an unfilled
        limit) reports ``None``; an opening order spins up a Position in the
        portfolio, an opposing order closes/reduces it and settles a trade-log
        entry when the position closes.  ``reference_price`` is accepted for
        shared-loop parity with the live client and unused here.
        """
        if order.legs:
            # Multi-leg orders need whole-group semantics this plain client
            # cannot honor; filling the primary leg alone would be a silent
            # lie, so report no fill and leave combo execution to a strategy
            # that supplies its own execution client on top of this one.
            self._log.warning(
                "[%s] multi-leg order unsupported by the plain backtest "
                "execution client — skipped",
                order.strategy,
            )
            return None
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
            df_entry = _slice_manage_frame(self.df_manage, start=fill_time)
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
                # A standalone option leg always prices from the real CBBO
                # surface; a leg the quote source cannot price aborts (no
                # underlying-close fallback — an option is not its underlying).
                fill_price = self._option_fill_price(order, fill_time)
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
            fill_price = self._option_fill_price(order, exit_time)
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
        """Force-close any positions still active at the end of the backtest."""
        if self.portfolio is None:
            return
        open_positions = [
            p for p in self.portfolio.open_positions() if p.venue == self.venue
        ]
        if not open_positions:
            return
        self._log.info("Force-closing %d remaining position(s).", len(open_positions))
        for pos in list(open_positions):
            self._force_close(pos)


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
