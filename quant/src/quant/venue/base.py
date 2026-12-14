"""Venue primitive — one swap-able unit that is simultaneously
the "broker" and the "market session" a strategy trades through.

Identity + session/calendar state + a market-data source + an execution client
in one object. Timezone lives inside the venue adapters (the Alpaca adapter
owns NY→UTC conversion); the decision boundary is always **UTC-naive**, which
``to_utc_naive`` enforces.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

import pandas as pd

from quant.instruments.base import Instrument

if TYPE_CHECKING:
    from quant.data.subscription import Subscription
    from quant.order import Order
    from quant.portfolio import Portfolio
    from quant.portfolio.base import Fill

# US-equity fallback hours (generous UTC envelope, logged when the calendar is
# unavailable). 13:30-20:00 UTC spans the regular US session across DST
# (≈09:30 EDT / 08:30 EST open → ≈16:00 / 15:00 close). Used only when no
# trading calendar is resolvable; the forced-close buffer below is applied to
# whatever close is in effect (calendar or default) in ``_build_session``, so
# no session path can forget it.
DEFAULT_OPEN = time(13, 30)
DEFAULT_CLOSE = time(20, 0)
FALLBACK_FORCE_CLOSE_BEFORE_MINUTES = 15


@runtime_checkable
class DataSourceProtocol(Protocol):
    """The single data seam both the venue's source and a strategy's handler share.

    Fulfills a typed ``(instrument, datatype, cadence)`` subscription over
    ``[start, end]`` with the canonical ``BARS_COLUMNS`` bar shape on both the
    backtest and live roots. ``adjustment`` selects the equity-bar space
    (``"all"`` adjusted / ``"raw"``); handlers for instruments without
    adjustments accept and ignore it; unsupported datatypes raise. extender
    implements one method and there is no ticker-based spelling to guess
    between. This is also re-exported by the engine as
    :class:`quant.core.protocols.DataHandlerProtocol`.
    """

    def get_data(
        self,
        subscription: Subscription,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        use_cache: bool = True,
        adjustment: str | None = None,
    ) -> pd.DataFrame:
        raise NotImplementedError


@runtime_checkable
class NaturalDataSurface(Protocol):
    """The strategy-facing natural data entry over the subscription-keyed seam.

    ``StrategyBase.fetch`` receives the venue and calls this surface directly:
    it names data by a typed ``Instrument`` + a cadence string (never a
    ``Subscription`` object), and the venue builds the key internally. Adding
    this as a protocol (not a method on :class:`DataSourceProtocol`) keeps the
    shipped subscription seam untouched.
    """

    def get_window(
        self,
        instrument: Instrument,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        cadence: str | None = None,
        use_cache: bool = True,
        adjustment: str | None = None,
    ) -> pd.DataFrame:
        """Window read over a typed instrument at a cadence string; empty frame
        when the instrument/cadence cannot be served."""
        raise NotImplementedError

    def subscribe(
        self,
        instrument: Instrument,
        *,
        kind: str = "bars",
        cadence: str | None = None,
        stop: threading.Event | None = None,
    ) -> AsyncIterator[Any]:
        """Event-driven settled-item channel: yields a ``Settled*`` item per
        closed bar/quote as it settles (live) or as the replay produces it
        (backtest). Optional — strategies may read via ``get_window`` only."""
        raise NotImplementedError


@runtime_checkable
class ExecutionClientProtocol(Protocol):
    """Venue execution seam: accepts a typed ``Order`` and reports a ``Fill``.

    The engine submits every order the author body builds (via
    ``make_order(instrument, …)`` from ``quant.order``) to the declared venue's
    execution client; the
    client resolves the fill and reports it (backtest: simulated from the
    closed tradable bar the engine supplies; live: reconciled broker fill). A
    ``None`` return means the order was not filled on this attempt (gated/rejected).
    """

    def submit(self, order: Order) -> Fill | None:
        raise NotImplementedError


@runtime_checkable
class CalendarProtocol(Protocol):
    """Resolves a trading date's open/close window in UTC-naive time.

    A full-day holiday / closed date returns ``None``. The canonical timestamp
    convention (naive UTC across the decision boundary) lives here: adapters
    must convert source-local times to UTC and strip the tz before returning.
    """

    def open_close_for(self, on: date) -> tuple[datetime, datetime] | None:
        """Return `(open_utc_naive, close_utc_naive)` for *on*, or ``None`` if closed."""


def to_utc_naive(dt: datetime | pd.Timestamp) -> datetime:
    """Enforce the naive-UTC boundary convention. Returns a tz-naive datetime.

    Timezone-aware values are normalized to UTC and stripped; naive values are
    treated as already-UTC (never re-localized). This is the only sanctioned
    way for decision code to obtain a timestamp from a venue adapter.
    """
    if isinstance(dt, pd.Timestamp):
        ts = dt.tz_convert("UTC") if dt.tzinfo is not None else dt
        return ts.tz_localize(None).to_pydatetime()
    if dt.tzinfo is None:
        return dt
    return dt.astimezone(UTC).replace(tzinfo=None)


@dataclass(frozen=True)
class SessionDay:
    """The open/close/forced-close window for one trading day (UTC-naive)."""

    on: date
    open: datetime
    close: datetime
    forced_close: datetime
    open_on_date: bool = True

    def is_open(self, now: datetime | pd.Timestamp) -> bool:
        if not self.open_on_date:
            return False
        n = to_utc_naive(now)
        return self.open <= n <= self.close

    def allows_entry(self, now: datetime | pd.Timestamp) -> bool:
        """Entry is gated on the open window; ``forced_close`` only bounds exits."""
        return self.is_open(now)


class Venue(Protocol):
    """The cohesive broker-and-session unit.

    A strategy/engine addresses all broker-and-session concerns through this
    object: ``data_source`` for bars, ``execution_client`` for orders,
    ``session_for``/``is_open_at`` for the calendar. ``id`` is stable per venue.
    """

    id: str
    # Both seams may be absent at construction: hosts attach them after the
    # venue is built (backtester ``_simulate``, trader live wiring).
    data_source: DataSourceProtocol | None
    execution_client: ExecutionClientProtocol | None

    def session_for(self, now: datetime | pd.Timestamp) -> SessionDay:
        raise NotImplementedError

    def is_open_at(self, now: datetime | pd.Timestamp) -> bool:
        raise NotImplementedError

    def allows_entry_at(self, now: datetime | pd.Timestamp) -> bool:
        raise NotImplementedError


class BaseVenue:
    """Shared session/calendar resolution for concrete venues.

    Recomputes on date rollover; falls back to documented default hours (with a
    log) when the calendar is unavailable or returns a closure. Subclasses set
    ``treat_no_calendar_as_closed``: live venues treat a failed lookup as
    closed-and-defaults; the backtest venue treats its simulation timeline as
    open-by-config.
    """

    id = "venue"

    def __init__(
        self,
        data_source: DataSourceProtocol | None = None,
        *,
        calendar: CalendarProtocol | None = None,
        execution_client: ExecutionClientProtocol | None = None,
        logger: logging.Logger | None = None,
        default_open: time = DEFAULT_OPEN,
        default_close: time = DEFAULT_CLOSE,
        force_close_before_minutes: int = FALLBACK_FORCE_CLOSE_BEFORE_MINUTES,
        treat_no_calendar_as_closed: bool = True,
    ) -> None:
        self.data_source = data_source
        self.calendar = calendar
        self.execution_client = execution_client
        self._logger = logger or logging.getLogger(
            f"{__name__}.{self.__class__.__name__}"
        )
        # Account/portfolio access (default ``None``, like the other seams). A
        # live venue derives a Qi ``Portfolio`` from its account state; the
        # backtest venue surfaces its simulation ledger; a session-only stub
        # leaves it unset. ``reconstruct_portfolio`` re-materialises it from the
        # underlying account.
        self.portfolio: Portfolio | None = None
        self._default_open = default_open
        self._default_close = default_close
        self._force_close_before_minutes = force_close_before_minutes
        self._treat_no_calendar_as_closed = treat_no_calendar_as_closed
        self._cached_date: date | None = None
        self._cached_session: SessionDay | None = None

    # ── account access ──────────────────────────────────────────────────
    def reconstruct_portfolio(self, now: object | None = None) -> Portfolio | None:
        """Materialise the venue's current account as a Qi ``Portfolio``.

        The base returns whatever ``portfolio`` is attached (``None`` when
        unset). A live venue overrides this to read real broker account state
        (``now`` keys any per-tick cache); a backtest venue surfaces its
        simulation ledger. The engine reads the portfolio from the venue rather
        than holding one, so the venue stays the single account boundary.
        """
        return self.portfolio

    # ── session resolution ──────────────────────────────────────────────
    def session_for(self, now: datetime | pd.Timestamp) -> SessionDay:
        n = to_utc_naive(now)
        cached = self._cached_session
        if self._cached_date != n.date() or cached is None:
            cached = self._build_session(n.date())
            self._cached_date = n.date()
            self._cached_session = cached
        return cached

    def is_open_at(self, now: datetime | pd.Timestamp) -> bool:
        return self.session_for(now).is_open(now)

    def allows_entry_at(self, now: datetime | pd.Timestamp) -> bool:
        return self.session_for(now).allows_entry(now)

    # ── data surface (strategies read bars through the venue) ───────────
    def get_data(
        self,
        subscription: Subscription,
        start: str | pd.Timestamp,
        end: str | pd.Timestamp,
        *,
        use_cache: bool = True,
        adjustment: str | None = None,
    ) -> pd.DataFrame:
        """Fulfill a subscription's window through the venue's data source.

        A thin strategy-facing proxy over the venue-owned handler: strategies
        call ``venue.get_data(subscription, start, end)`` and never scrape a
        handler. Returns an empty frame when the venue has no data source.
        """
        source = self.data_source
        if source is None:
            return pd.DataFrame()
        return source.get_data(
            subscription, start, end, use_cache=use_cache, adjustment=adjustment
        )

    # ── internals ───────────────────────────────────────────────────────
    def _build_session(self, on: date) -> SessionDay:
        raw = self._open_close_on(on)
        if raw is None:
            if self._treat_no_calendar_as_closed:
                self._logger.info(
                    "Market closed on %s (no calendar entry); using default hours", on
                )
            close_dt = _naive(on, self._default_close)
            return SessionDay(
                on,
                _naive(on, self._default_open),
                close_dt,
                # Forced close is derived once, from the close in effect minus
                # the buffer — never a separately configured time, so the
                # calendar-less fallback cannot forget the buffer.
                close_dt - timedelta(minutes=self._force_close_before_minutes),
                open_on_date=not self._treat_no_calendar_as_closed,
            )
        open_dt, close_dt = raw
        forced = close_dt - timedelta(minutes=self._force_close_before_minutes)
        return SessionDay(on, open_dt, close_dt, forced, open_on_date=True)

    def _open_close_on(self, on: date) -> tuple[datetime, datetime] | None:
        if self.calendar is None:
            return None
        try:
            return self.calendar.open_close_for(on)
        except Exception as exc:  # pragma: no cover - defensive boundary
            self._logger.warning(
                "calendar lookup failed for %s (%s); falling back to defaults", on, exc
            )
            return None


def _naive(on: date, t: time) -> datetime:
    return datetime.combine(on, t)
