"""AlpacaVenue — the live venue: auth + accounting + calendar + data + execution.

Timezone (NY→UTC) is owned inside this adapter, so the decision boundary stays
naive-UTC. ``AlpacaVenue`` is the self-contained live execution context a
strategy trades through: it owns broker **auth** (a ``clients`` ledger of
``TradingClient``s), **account access** (reads real broker positions/cash and
derives a Qi ``Portfolio``), the **calendar**, the **data source**, and the
**execution client**. All are injectable so the venue is testable without keys;
defaults are constructed in ``__init__`` when not injected.
"""

from __future__ import annotations

import contextlib
import logging
import os
import threading
from collections.abc import Callable
from datetime import date, datetime, timezone
from typing import TYPE_CHECKING

import pandas as pd

from quant.data.options import QuoteSource
from quant.portfolio import Fill, Portfolio, Side
from quant.venue.base import (
    DEFAULT_CLOSE,
    DEFAULT_OPEN,
    BaseVenue,
    CalendarProtocol,
    DataSourceProtocol,
    ExecutionClientProtocol,
)
from quant.venue.live import LiveExecutionClient

if TYPE_CHECKING:
    from alpaca.trading.client import TradingClient

_log = logging.getLogger(__name__)

# AlpacaAccount only touches broker models/stubs; ``read`` returns a generic
# position collection. Position/model types vary by SDK+stub, so a loose
# ``object`` annotation keeps the venue broker-agnostic without ``Any``.
PositionList = list[object]

# Broker trading-account definitions: (client key, candidate key env vars,
# candidate secret env vars, paper flag). Identical to the former
# AlpacaDataHandler ledger — the venue owns auth now, so the data handler
# (data-only) is injected with a client reference instead of building its own.
_BROKER_CLIENT_DEFS: tuple[tuple[str, tuple[str, ...], tuple[str, ...], bool], ...] = (
    (
        "paper",
        ("ALPACA_PAPER_API_KEY", "ALPACA_API_KEY"),
        ("ALPACA_PAPER_API_SECRET", "ALPACA_API_SECRET"),
        True,
    ),
    ("paper1", ("ALPACA_PAPER1_API_KEY",), ("ALPACA_PAPER1_API_SECRET",), True),
    ("paper2", ("ALPACA_PAPER2_API_KEY",), ("ALPACA_PAPER2_API_SECRET",), True),
    ("prod", ("ALPACA_LIVE_API_KEY",), ("ALPACA_LIVE_API_SECRET",), False),
)


def _minute_key(now: object) -> object:
    """A comparable cache key for one tick's account snapshot.

    Normalises *now* (a datetime or pd.Timestamp in any zone) to a naive-UTC
    minute; absent *now* falls back to the wall clock. ``None`` is never
    returned, so every call has a key (unlike a bare wall-clock fallback, two
    same-minute ticks keep distinct keys when their ``now`` differs).
    """

    if now is None:
        # datetime.UTC does not exist in this interpreter build; use timezone.utc.
        return datetime.now(timezone.utc).replace(second=0, microsecond=0)  # noqa: UP017
    try:
        ts = pd.Timestamp(now)  # type: ignore[invalid-argument-type]
    except Exception:
        try:
            return now.replace(second=0, microsecond=0)  # type: ignore[union-attr]
        except Exception:
            return now
    if getattr(ts, "tzinfo", None) is not None:
        with contextlib.suppress(Exception):
            ts = ts.tz_convert("UTC")
    try:
        return ts.floor("min")
    except Exception:
        return ts.replace(second=0, microsecond=0)


def build_alpaca_clients(
    logger: logging.Logger | None = None,
) -> dict[str, TradingClient]:
    """Build the broker ``clients`` ledger from configured env credentials.

    One ``TradingClient`` per present key+secret pair in ``_BROKER_CLIENT_DEFS``;
    an entry whose key or secret is absent is skipped. This is the single
    auth ledger the venue owns; ``LiveExecutionClient`` and (for option-data
    reads) ``AlpacaDataHandler`` hold a reference to it. The alpaca SDK import
    is deferred so importing this module never pulls alpaca-py eagerly.
    """
    from alpaca.trading.client import TradingClient  # noqa: PLC0415

    log = logger or _log
    clients: dict[str, TradingClient] = {}
    for name, key_envs, secret_envs, paper in _BROKER_CLIENT_DEFS:
        key = next((os.getenv(k) for k in key_envs if os.getenv(k)), None)
        secret = next((os.getenv(s) for s in secret_envs if os.getenv(s)), None)
        if key and secret:
            try:
                clients[name] = TradingClient(
                    api_key=key, secret_key=secret, paper=paper
                )
            except Exception as e:  # a bad credential must not kill boot
                log.warning("Failed to init %s Client: %s", name, e)
    return clients


def _pos_value(pos: object, name: str, default: float) -> float:
    """Best-effort float of a broker position attribute (``pos`` may be a real
    alpaca model or a stub/dict in tests)."""
    if isinstance(pos, dict):
        raw = pos.get(name)  # type: ignore[invalid-argument-type]
    else:
        raw = getattr(pos, name, None)
    try:
        return float(raw)  # type: ignore[invalid-argument-type]
    except (TypeError, ValueError):
        return default


def _symbol_owners(strategies: list) -> dict[str, str]:
    """Map each declared symbol to the strategy that trades it.

    A broker account can hold positions from several strategies on one venue;
    attribution lets an author body scope ``portfolio.open_positions(name)``
    to its own positions. The venue's ``strategies`` provide the declared
    instruments/subscriptions; the first strategy declaring a symbol wins.
    """
    owners: dict[str, str] = {}
    for s in strategies:
        name = getattr(s, "name", None) or type(s).__name__
        for instr in list(getattr(s, "instruments", None) or []):
            sym = getattr(instr, "symbol", None)
            if sym:
                owners.setdefault(str(sym), name)
        for sub in list(getattr(s, "subscriptions", None) or []):
            instr = getattr(sub, "instrument", None)
            if instr is not None and getattr(instr, "symbol", None):
                owners.setdefault(str(instr.symbol), name)
    return owners


def reconstruct_portfolio_from_account(
    positions: PositionList,
    cash: float,
    *,
    venue: str = "alpaca",
    starting_equity: float = 0.0,
    instrument_for: Callable[[str], object] | None = None,
    symbol_strategy: dict[str, str] | None = None,
) -> Portfolio:
    """Derive a Qi ``Portfolio`` from real broker account state.

    Broker positions (each carrying ``symbol``, signed ``qty``,
    ``avg_entry_price``, and optionally ``current_price``) are presented as
    ``Fill``s through the shared ``Portfolio.apply_fill`` machinery, and the
    ledger's cash is set from the broker cash. ``current_price`` is carried on
    ``addon_data`` so unrealized PnL can be priced without an extra fetch.
    Reusing the fill-driven Portfolio keeps backtest/live semantics identical.
    """
    pf = Portfolio(starting_equity=float(starting_equity), name=venue)
    for pos in positions:
        if isinstance(pos, dict):
            symbol = pos.get("symbol")  # type: ignore[invalid-argument-type]
        else:
            symbol = getattr(pos, "symbol", None)
        qty = _pos_value(pos, "qty", 0.0)
        if not symbol or qty == 0:
            continue
        current = _pos_value(pos, "current_price", 0.0)
        fill = Fill(
            venue=venue,
            symbol=str(symbol),
            side=Side.SELL if qty < 0 else Side.BUY,
            qty=abs(qty),
            price=_pos_value(pos, "avg_entry_price", 0.0),
            strategy=(symbol_strategy or {}).get(str(symbol))
            if symbol_strategy
            else None,
            instrument=(  # type: ignore[invalid-argument-type]
                instrument_for(str(symbol)) if instrument_for else None
            ),
            addon_data={"current_price": current} if current else {},
        )
        pf.apply_fill(fill)
    pf.cash = float(cash)
    return pf


class AlpacaAccount:
    """Account access for a live venue: reads real broker positions and cash.

    Uses the first configured broker client by default; usable only against a
    real or stubbed client via ``read()``, which returns ``(positions, cash)``.
    """

    def __init__(
        self,
        clients: dict[str, TradingClient],
        *,
        logger: logging.Logger | None = None,
    ) -> None:
        self._clients = clients
        self._log = logger or _log

    def read(self) -> tuple[PositionList, float]:
        """Read ``(positions, cash)`` from the broker account (first client)."""
        client = next(iter(self._clients.values()), None)
        if client is None:
            return [], 0.0
        positions = list(client.get_all_positions() or [])
        account = getattr(client, "get_account", lambda: None)()
        cash = _pos_value(account, "cash", 0.0) if account is not None else 0.0
        return positions, cash


class AlpacaCalendar(CalendarProtocol):
    """Wraps the Alpaca Calendar API into naive-UTC open/close windows.

    ``open_close_for`` resolves a date's calendar entry and converts the
    NY-local open/close into UTC-naive times (handling DST/holidays/early
    closes that Alpaca's calendar already encodes). A day with no calendar
    entry is a market closure — returns ``None``.
    """

    def __init__(
        self, client: TradingClient | None, *, logger: logging.Logger | None = None
    ) -> None:
        self._client = client
        self._logger = logger or _log

    def open_close_for(self, on: date) -> tuple[datetime, datetime] | None:
        if self._client is None:
            return None
        from alpaca.trading.requests import GetCalendarRequest  # noqa: PLC0415

        req = GetCalendarRequest(start=on, end=on)
        raw = self._client.get_calendar(req)
        calendar_list = raw if isinstance(raw, list) else []
        if not calendar_list:
            return None
        cal = calendar_list[0]
        ny_open = pd.Timestamp(cal.open, tz="America/New_York")
        ny_close = pd.Timestamp(cal.close, tz="America/New_York")
        return (
            ny_open.tz_convert("UTC").tz_localize(None).to_pydatetime(),
            ny_close.tz_convert("UTC").tz_localize(None).to_pydatetime(),
        )


class AlpacaVenue(BaseVenue):
    """Live equity venue: auth + account access + session + data + execution.

    Session = Alpaca calendar (with fallback); data = ``AlpacaDataHandler``;
    account = ``AlpacaAccount`` (real broker positions/cash ->
    ``reconstruct_portfolio``); execution = ``LiveExecutionClient`` bound to the
    venue's broker ``clients`` and strategies. ``id`` is the stable
    ``"alpaca"``.
    """

    id = "alpaca"

    def __init__(
        self,
        data_source: DataSourceProtocol | None = None,
        *,
        clients: dict[str, TradingClient] | None = None,
        strategies: list | None = None,
        account: object | None = None,
        calendar: CalendarProtocol | None = None,
        execution_client: ExecutionClientProtocol | None = None,
        option_quote_source: QuoteSource | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        log = logger or logging.getLogger(f"{__name__}.{self.__class__.__name__}")
        clients = clients if clients is not None else build_alpaca_clients(log)
        strategies = strategies if strategies is not None else []
        super().__init__(
            data_source=data_source,
            calendar=calendar,
            execution_client=None,
            logger=log,
            default_open=DEFAULT_OPEN,
            default_close=DEFAULT_CLOSE,
            treat_no_calendar_as_closed=True,
        )
        # The auth ledger + account access + execution client are wired in
        # __init__ (single construction). The execution client reconciles fills
        # broker-side; it does not mutate a separate Qi Portfolio — the next
        # ``reconstruct_portfolio`` reflects the post-fill account.
        self.clients = clients
        self.strategies = list(strategies)
        self.account = (
            account if account is not None else AlpacaAccount(clients, logger=log)
        )
        self.execution_client = (
            execution_client
            if execution_client is not None
            else LiveExecutionClient(
                venue=self,
                clients=clients,
                strategies=list(strategies),
                logger=log,
            )
        )
        # Injected live quote surface (None falls back to the data
        # handler's own data clients via ``option_quote_source``).
        self._option_quote_source = option_quote_source
        # Account-read memoization: one broker read per tick (keyed by ``now``)
        # shared by every strategy on this venue, guarded against the trader's
        # concurrent dispatch threads.
        self._portfolio_lock = threading.Lock()
        self._portfolio_cache_ts: object | None = None

    def option_quote_source(self) -> QuoteSource | None:
        """Live quote surface wired through the venue's data handler.

        Wraps the data handler's ``OptionHistoricalDataClient`` (plus its
        ``stock_client`` when present) in the Alpaca quote source so the live
        execution client prices fills off the same consolidated quote surface
        the backtest venue reads — the source branches on each typed
        instrument's asset class. Live quotes are real-time and backtest
        quotes are injected, but both venues resolve the same canonical quote
        shape (parity by contract). Returns ``None`` when no data handler /
        option client is attached or an explicit source was injected instead.
        """
        if self._option_quote_source is not None:
            return self._option_quote_source
        # The venue's data source for the alpaca id is ``AlpacaDataHandler``,
        # which owns the live ``OptionHistoricalDataClient`` + ``stock_client``
        # (data-only auth from the venue's injected ledger).
        client = getattr(self.data_source, "option_historical_client", None)
        if client is None:
            return None
        from quant.data.options import AlpacaQuoteSource  # noqa: PLC0415

        return AlpacaQuoteSource(
            client,
            stock_client=getattr(self.data_source, "stock_client", None),
            logger=self._logger,
        )

    def reconstruct_portfolio(self, now: object | None = None) -> Portfolio | None:
        """Re-materialise the Qi ``Portfolio`` from the broker account.

        Reads real positions/cash via ``account`` and rebuilds the portfolio,
        memoized per tick window keyed by ``now`` (one broker read per venue
        per tick, shared across the venue's strategies). Both the trader and
        the engine call this with the same per-tick ``now``; the lock keeps
        concurrent dispatch threads from double-reading or racing on
        ``account``. An absent ``now`` falls back to the wall clock, so direct
        single-tick callers are unaffected.
        """
        now_min = _minute_key(now)
        with self._portfolio_lock:
            if (
                self._portfolio_cache_ts is not None
                and self._portfolio_cache_ts == now_min
                and self.portfolio is not None
            ):
                return self.portfolio
            positions, cash = self.account.read()  # type: ignore[unresolved-attribute]
            self.portfolio = reconstruct_portfolio_from_account(
                positions,
                cash,
                venue=self.id,
                symbol_strategy=_symbol_owners(self.strategies),
            )
            self._portfolio_cache_ts = now_min
            return self.portfolio
