"""BacktestVenue — a simulation-timeline venue.

State is answered exclusively from the *injected* simulation ``now`` + the
configured window — never the host wall clock — so the same simulated
timestamp always yields the same open/closed answer, independent of when or
where the run executes (determinism). A ``calendar`` may mark specific days
closed (e.g. holidays); with no calendar the venue is open during its hours.

``BacktestExecutionClient`` is this venue's execution client and the only
backtest fill simulator. It owns the run ledger (active positions, trade log,
running equity) and speaks two surfaces:

* the typed-order seam — ``submit(order)`` prices and simulates a fill
  (limit-crossing rules), and
* the run-ledger surface fed by ``submit`` and the end-of-run ``force_close_remaining``,
  so fills honor the entry/exit timing rules and record into the same ledger
  that ``Backtester.compute_equity_curve`` / ``calculate_performance_metrics``
  read.

A fill is priced from what the market offered at the fill instant. A bar is the
series a strategy analyses, not an offer: pricing a fill from a bar is an
approximation, used only when the host injected no quote tape, and each such
use is logged. The host injects the tape itself (a recorded quote/trade series,
a test double) as ``price_at``; live needs no equivalent because the broker's
fill already is the quote.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import time

import pandas as pd

from quant.instruments.base import Instrument
from quant.order import Order, OrderPriceType, make_order
from quant.portfolio import Fill, Portfolio, Position, Side
from quant.utils.fills import apply_slippage, calculate_fill_time, tradable_close_at
from quant.utils.strategy_config import BaseStrategyConfig
from quant.utils.time import is_daily_cadence
from quant.venue.base import (
    DEFAULT_CLOSE,
    DEFAULT_OPEN,
    BaseVenue,
    CalendarProtocol,
    ExecutionClientProtocol,
)


class BacktestExecutionClient:
    """Backtest fill engine: typed ``Order`` -> simulated fill + run ledger.

    The backtest venue's execution client simulates the fill for every order
    the engine submits (typed ``submit`` seam) and for every entry/exit the
    shared per-bar loop dispatches (the duck surface absorbed into this
    client). A fill prices at the fill instant ``T+I+DATA_DELAY``: from the
    market price the injected ``price_at`` tape reports there, or — when the
    host injected no tape or the tape has nothing at that instant — from the
    *tradable* price of the bar the clock lands in (a logged approximation, so
    the author body ran on adjusted bars while the fill is in tradable space).
    Fills honor the entry/exit timing rules (with slippage) and record into the
    injected run ledger (positions, ``trade_log``, ``running_equity``) from
    which the backtester computes the equity curve and performance metrics.

    The ledger lists are injected by reference, so ``Backtester`` keeps its
    own ``trade_log`` / positions attributes and reads the run's results back
    from this client after ``force_close_remaining``.

    Gating: an order outside the fill rules is not filled and never touches
    the portfolio — a MARKET order fills at the market price; a LIMIT order
    fills only when the limit is crossed (BUY: market <= limit; SELL: market
    >= limit); an order with no resolvable positive price (or an unfilled
    limit) reports ``None``. Entry-window/direction gating lives on the
    engine's shared entry gate; the pipeline's session gate decides whether a
    delivered frame is allowed to reach ``submit`` at all.
    """

    def __init__(
        self,
        *,
        config: BaseStrategyConfig | None = None,
        ticker: str | None = None,
        logger: logging.Logger | None = None,
        df_manage: pd.DataFrame | None = None,
        source: object | None = None,
        window: tuple[object, object] | None = None,
        active_positions: list | None = None,
        trade_log: list | None = None,
        starting_equity: float = 0.0,
        running_equity: float = 0.0,
        portfolio: Portfolio | None = None,
        venue: str = "backtest",
        update_reason_stats: Callable[[dict], None] | None = None,
        price_source: Callable[[Order], float | None] | None = None,
        price_at: Callable[[object, pd.Timestamp, str], float | None] | None = None,
    ) -> None:
        self.config = config
        self.ticker = ticker
        self._log = logger or logging.getLogger(__name__)

        # Bar data (manage resolution) the shared loop consumes.
        # Tradable-space price frame. A caller may hand it in, or let the client
        # materialise it from *source* on first use — a strategy names its series
        # at the read call, so nothing is declared ahead of the run for this.
        self.df_manage: pd.DataFrame = (
            df_manage if df_manage is not None else pd.DataFrame()
        )
        self._source = source
        self._window = window
        # One warning per client when a source cannot price fills: the run would
        # otherwise never fill and say nothing about why.
        self._unpriced_source_warned = False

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
        # Market price at the fill instant: ``(instrument, at, side) -> price``
        # with ``side`` one of ``"buy"`` / ``"sell"`` and ``at`` the fill clock
        # instant. Returns the price the market offered at/after that instant,
        # or ``None`` when the tape has nothing there. Injected by the host
        # (a recorded quote/trade tape, a test double); absent, the run prices
        # its fills from bars instead, which is logged as an approximation.
        self._price_at: Callable[[object, pd.Timestamp, str], float | None] | None = (
            price_at
        )
        # One INFO line per client naming the seam that prices its fills, so a
        # run can be read off its log without guessing.
        self._pricing_path_logged = False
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
        fill is priced from the market at the fill clock ``T+I+DATA_DELAY``
        (``calculate_fill_time``): the injected ``price_at`` tape's price when
        it has one, else the bar approximation — with per-side slippage on top
        either way, because the author body ran on adjusted bars while
        execution is in tradable space. Without a clock (direct seam calls),
        the fill prices at the injected ``price_source`` with the same
        limit-crossing rule. Both paths route through ``_apply_fill``, so every
        applied fill books its realized dollar PnL (via ``Instrument.pnl``)
        immediately and a full close also appends the trade-log entry; an order
        with no resolvable positive price (or an unfilled limit), or with no
        attached portfolio to apply to, reports ``None``. ``reference_price`` is
        accepted for shared-loop parity with the live client and unused here.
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
            self._ensure_manage(order.instrument, cadence)
            self._log_pricing_path()
            raw_market = self._market_price_at(order, fill_time, cadence)
            if raw_market is None:
                return None
            direction = 1 if order.side is Side.BUY else -1
            market = apply_slippage(fill_config, raw_market, direction, is_entry=True)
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
        )
        return self._apply_fill(order, fill)

    # ── market pricing at the fill instant ───────────────────────────────
    def _log_pricing_path(self) -> None:
        """Name, once per client, the seam that prices this run's fills."""
        if self._pricing_path_logged:
            return
        self._pricing_path_logged = True
        if self._price_at is not None:
            self._log.info(
                "backtest fills are priced from the injected price_at market "
                "tape; a fill the tape has nothing for is priced from bars, "
                "logged each time"
            )
            return
        self._log.info(
            "backtest fills are priced from bar closes (bar approximation: no "
            "price_at market tape was injected)"
        )

    def _market_price_at(
        self, order: Order, fill_time: pd.Timestamp, cadence: str
    ) -> float | None:
        """The market price offered at *fill_time*, or ``None`` (warned).

        The injected ``price_at`` tape answers first: it is the price the
        market actually offered at the fill instant, which is what live gets
        from the broker's fill. Only when no tape was injected, or the tape has
        nothing at that instant, does the bar approximation price the fill. A
        fill neither path can price is refused with a warning naming the order,
        the fill clock, the cadence, and the frame the run priced from — never
        a silent ``None``.
        """
        if self._price_at is not None:
            side = "buy" if order.side is Side.BUY else "sell"
            quote = self._tape_price(order, fill_time, side)
            if quote is not None:
                return quote
        bar_price = self._bar_price_at(fill_time, cadence)
        if bar_price is not None and bar_price > 0:
            return bar_price
        frame = self.df_manage
        self._log.warning(
            "[%s] no market price for %s at fill clock %s (cadence %s, price_at "
            "%s): the frame holds %d bar(s), last %s, columns %s — order not filled",
            order.strategy,
            order.instrument.symbol,
            fill_time,
            cadence,
            "injected" if self._price_at is not None else "not injected",
            len(frame),
            frame.index[-1] if len(frame) else None,
            list(frame.columns),
        )
        return None

    def _tape_price(
        self, order: Order, fill_time: pd.Timestamp, side: str
    ) -> float | None:
        """The injected tape's price for *order* at *fill_time* (``None``: none)."""
        price_at = self._price_at
        if price_at is None:
            return None
        try:
            quote = price_at(order.instrument, fill_time, side)
        except Exception:
            # A host tape that raises must not abort the run: the fill falls
            # back to the bar approximation, logged here.
            self._log.exception(
                "price_at tape failed for %s at %s — pricing the fill from bars",
                order.instrument.symbol,
                fill_time,
            )
            return None
        if quote is None or float(quote) <= 0:
            self._log.debug(
                "price_at tape has no %s price for %s at %s — pricing the fill "
                "from bars",
                side,
                order.instrument.symbol,
                fill_time,
            )
            return None
        return float(quote)

    def _bar_price_at(self, fill_time: pd.Timestamp, cadence: str) -> float | None:
        """Bar-approximation price for a fill at *fill_time*.

        A bar is the series a strategy analysed, so its price stands in for a
        quote the run did not record. Daily-or-longer cadences fill at a
        session open: the bar is the one stamped for the fill instant's
        session, and its ``Open`` is the first price that session traded.
        Intraday cadences fill at the bar at/after the fill clock, at its
        tradable close.
        """
        frame = self.df_manage
        if frame.empty:
            return None
        if is_daily_cadence(cadence):
            row = self._session_bar(fill_time)
            if row is None or "Open" not in frame.columns:
                return None
            return float(row["Open"])
        window = self._slice_manage(start=fill_time)
        if window.empty:
            return None
        try:
            return tradable_close_at(window.iloc[0])
        except KeyError:
            return None

    def _session_bar(self, fill_time: pd.Timestamp) -> pd.Series | None:
        """The bar stamped for *fill_time*'s session, else the next one that exists.

        Daily bar stamps are session dates (tz-naive midnight) while the daily
        fill clock is that session's open (09:30 ET, e.g. 14:30 UTC), so
        selecting the first bar at/after the clock would skip the very session
        the fill belongs to. A session with no bar — a holiday or a closure —
        moves the fill forward to the next bar that exists, logged, because the
        fill then happened at the next tradable print.
        """
        # The fill clock is already canonical naive UTC (``calculate_fill_time``
        # owns tz normalization), so its date names the session a daily bar is
        # stamped for; the slice starts at that session's bar, or at the first
        # bar after it when the session has none.
        instant = pd.Timestamp(fill_time)
        window = self._slice_manage(start=pd.Timestamp(instant.date()))
        if window.empty:
            return None
        stamp = pd.Timestamp(window.index[0])
        if stamp.date() != instant.date():
            self._log.debug(
                "no bar for session %s; the fill at %s moves forward to the %s bar",
                instant.date(),
                fill_time,
                stamp,
            )
        return window.iloc[0]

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
        key = (order.venue, order.instrument.symbol)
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
        self._ensure_manage(instrument, self._cadence)
        if self.df_manage.empty:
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
        """Close any positions still active at the end of the backtest."""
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

    # ── Shared helpers ─────────────────────────────────────────────────────
    def _ensure_manage(self, instrument: object, cadence: str) -> None:
        """Materialise the tradable price frame from the source, once.

        The frame is the series the strategy reads, so a run prices fills from
        the same bars its decisions saw. It is loaded on first use because
        nothing declares it up front; a client constructed with an explicit
        ``df_manage`` keeps that frame instead.

        A subclass that overrides ``submit`` owns its own fills and therefore
        never reaches the base branch below — it must either pass ``df_manage``
        at construction (the usual case: the host already holds the run frame)
        or call this helper with the cadence of the frame it prices from.
        """
        if not self.df_manage.empty or self._source is None or self._window is None:
            return
        load = getattr(self._source, "get_data", None)
        if load is None and not self._unpriced_source_warned:
            # A source that cannot answer a read would leave every order
            # unfilled with no explanation; say so once, then stay quiet so a
            # long run does not flood the log.
            self._unpriced_source_warned = True
            self._log.warning(
                "fill source %s exposes no get_data; orders will not fill",
                type(self._source).__name__,
            )
            return
        instrument_obj = getattr(instrument, "instrument", None) or instrument
        if load is None or instrument_obj is None:
            return
        kind, interval = "bars", cadence
        try:
            frame = load(
                instrument_obj, kind, interval, self._window[0], self._window[1]
            )
        except Exception:  # a mis-wired source must not crash the fill path
            self._log.exception("could not load the tradable price frame")
            return
        if frame is not None and not frame.empty:
            self.df_manage = frame.sort_index()

    def _slice_manage(
        self,
        start: str | pd.Timestamp | None = None,
        end: str | pd.Timestamp | None = None,
    ) -> pd.DataFrame:
        """Slice manage-resolution data for a time window."""
        if self.df_manage.empty:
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
        *,
        calendar: CalendarProtocol | None = None,
        execution_client: ExecutionClientProtocol | None = None,
        logger: logging.Logger | None = None,
        open_time: time = DEFAULT_OPEN,
        close_time: time = DEFAULT_CLOSE,
        force_close_before_minutes: int = 15,
    ) -> None:
        super().__init__(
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
