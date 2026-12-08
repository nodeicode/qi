"""Trading Engine — shared decision harness for backtest and live (node pipeline).

``TradingEngine`` is the single deterministic decision entry point both
environments drive: the class name, import path, and public entry points
(``process_strategy(strategy, now, venue)`` and ``warmup(now)``) are
unchanged. Its decision path is a typed, acyclic **node pipeline**
(``quant.core.nodes``) in pinned order — ResolveSubscriptions → DetermineDue
→ GateBySession → ServeData → ShapeEvents → decide → SubmitDecisions →
Transcript — topologically identical in backtest and live (parity is the
arrows). Only the *bodies* of the replaceable nodes (``DetermineDue`` custom
scheduling, data adapters at the ServeData→ShapeEvents seam) are
strategy-selectable; the venue-session gate is pinned and never replaceable.

The engine resolves the strategy's declared subscriptions, serves closed
bars from per-subscription ``_buffers`` (backtest replay or live data
source), feeds the author body ``decide(events, portfolio)`` the typed event
stream plus the injected read-only Portfolio, submits the returned typed
``Order``/``ExitIntent`` items to the venue's execution client, and records
a deterministic decision transcript — so replay of (event stream + body +
venue) reproduces identical decisions. The venue is the only seam that
differs between backtest and live.
"""

from __future__ import annotations

import datetime
import logging
from typing import Any

import pandas as pd

from quant.core.nodes import (
    DataAdapter,
    DecideInput,
    DetermineDueInput,
    Events,
    GateInput,
    PipelineNodes,
    ResolveSubscriptionsInput,
    ServeDataInput,
    ShapeEventsInput,
    SubmitInput,
    TranscriptInput,
    exit_to_order,
    resolve_default_nodes,
)
from quant.core.protocols import StrategyProtocol
from quant.instruments.base import Instrument
from quant.observability import MonitorEmit
from quant.order import Order
from quant.portfolio import Portfolio as _Portfolio
from quant.portfolio.base import Fill
from quant.strategies.base import (  # layering-ok (author items the engine routes)
    ExitIntent,
)
from quant.utils.strategy_config import BaseStrategyConfig
from quant.utils.time import closed_bar_asof
from quant.venue.base import DataSourceProtocol, Venue, to_utc_naive

__all__ = ["Events", "TradingEngine"]


def _iso(value: datetime.datetime | pd.Timestamp) -> str:
    """Deterministic ISO string for transcript/tests (tz-naive or naive-UTC).

    Normalizes through the venue boundary helper, the only sanctioned tz
    conversion on the decision path — never re-derived inline here. The
    ``str`` fallback keeps the transcript resilient to stray non-timestamp
    values without weakening the parameter type.
    """
    try:
        return to_utc_naive(pd.Timestamp(value)).isoformat()
    except (TypeError, ValueError):
        return str(value)


def _order_record(order: Order) -> dict:
    """Deterministic transcript record for a typed ``Order`` (no wall-clock ts)."""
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


def _exit_record(intent: ExitIntent) -> dict:
    """Deterministic transcript record for an ``ExitIntent`` manage-pass item."""
    pos = intent.position
    qty = float(getattr(pos, "qty", 0.0) or 0.0)
    return {
        "kind": "exit",
        "strategy": intent.strategy,
        "symbol": str(getattr(pos, "symbol", getattr(pos, "Ticker", "?"))),
        "qty": qty,
        "reason": intent.reason,
    }


def _item_record(item: Order | ExitIntent) -> dict:
    """Transcript record for one decision item (typed Order / ExitIntent / other)."""
    if isinstance(item, Order):
        return _order_record(item)
    if isinstance(item, ExitIntent):
        return _exit_record(item)
    return {"kind": "other", "value": str(item)}


def _fill_record(fill: Fill | None) -> dict | None:
    """Deterministic transcript record for one reported fill (or ``None``)."""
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


class TradingEngine:
    """Shared decision harness used by both backtester and live trader.

    One per strategy. ``process_strategy`` runs the typed node pipeline over
    the strategy's declared subscriptions, closed bars, and the read-only
    Portfolio; submits typed orders/exit intents to the venue; and records a
    deterministic decision transcript. Scheduling is per-subscription cadence
    on closed data PLUS the venue's session calendar.
    """

    #: Max per-subscription buffers kept (bounded map keyed by subscription).
    _BUFFER_MAXLEN: int = 64

    def __init__(
        self,
        strategy: StrategyProtocol,
        data_handler: DataSourceProtocol | None = None,
        *,
        monitor_emit: MonitorEmit | None = None,
        portfolio: _Portfolio | None = None,
    ) -> None:
        config = getattr(strategy, "config", None)
        if not isinstance(config, BaseStrategyConfig):
            raise TypeError(
                f"Strategy {type(strategy).__name__!r} config must be a "
                "BaseStrategyConfig instance"
            )
        self.strategy = strategy
        # Author-body lookback (calendar days) served per tick. The strategy
        # config owns the knob (``BARS_LOOKBACK_DAYS``, default 120); the
        # engine holds no duplicate default — a strategy that needs a longer
        # trailing window raises it on its config and the served window
        # follows. The pre-load/live data tail must cover the requested span.
        self._lookback_days: int = int(config.BARS_LOOKBACK_DAYS)
        # Data handler fulfilling ``get_data(subscription, ...)`` (live
        # AlpacaDataHandler, or the seeded BacktestDataHandler in backtest).
        # ``None`` is a real mode: bars then come from the venue's own
        # ``data_source`` (the ServeData node falls back per-tick).
        self.data_handler = data_handler
        self._monitor_emit = monitor_emit
        self._log = logging.getLogger(
            f"{__name__}.{getattr(strategy, 'name', 'engine')}"
        )
        # The account the author body sizes/exits against (read-only view is
        # injected into ``decide``). Wired by the host (Backtester / trader).
        self.portfolio: _Portfolio | None = portfolio

        # Per-subscription closed-bar cache keyed by ``Subscription.key()``
        # (bounded): feeds the author body's reads (backtest replay / live
        # source). ``_last_delivered`` tracks the bar-open served per key so a
        # subscription is driven only when its cadence advances.
        self._buffers: dict[tuple, pd.DataFrame] = {}
        self._last_delivered: dict[tuple, pd.Timestamp] = {}

        # Deterministic decision transcript (event stream + body + venue
        # effects) — the artifact replay/determinism goldens are pinned to.
        self.transcript: list[dict] = []

        # The typed pipeline: default bodies overlaid with the strategy's
        # config-declared node overrides (``config.node_bodies`` /
        # ``config.data_adapters``). ``resolve_default_nodes`` rejects any
        # override on a non-replaceable node (e.g. ``GateBySession``) at
        # construction — the venue-session gate is pinned (spec
        # `decision-engine` Session gate authority).
        self._config_fingerprint = self._fingerprint_config(config)
        self._nodes: PipelineNodes = resolve_default_nodes(
            dict(getattr(config, "node_bodies", None) or {})
        )
        self._adapters = self._validated_adapters(config)
        self._declared_instruments = tuple(self._collect_declared_instruments())
        self._validate_distinct_subscriptions()

    # ─ declarative-config fingerprint + re-resolution (live config reload) ─

    def _fingerprint_config(self, config: BaseStrategyConfig | None) -> tuple[Any, ...]:
        """A stable key for the declarative fields the engine caches.

        ``node_bodies`` / ``data_adapters`` / ``instruments`` /
        ``subscriptions`` are the fields that decide the node topology, the
        adapter bodies, and the declared instrument set. The live trader's
        config sync mutates a strategy's config in place; comparing a
        fingerprint of just these fields detects that change so the engine can
        re-resolve its caches atomically (spec `decision-engine` Signal cache
        and warm start: config change invalidates state).

        ``node_bodies`` values and ``data_adapters`` entries are arbitrary
        bodies, compared by identity (a reload creates fresh bodies); declared
        instruments/subscriptions compare by their canonical ``key()`` so a
        re-ordered or edited declaration is still caught.
        """

        def _subkeys(field: str) -> tuple:
            items = getattr(config, field, None) or []

            def _key(item: object) -> object:
                # Declared instruments/subscriptions carry a canonical ``key()``;
                # a foreign item falls back to its identity so it still
                # fingerprints (and a reload with a fresh object is caught).
                return getattr(item, "key", lambda: id(item))()

            return tuple(_key(i) for i in items)

        return (
            tuple(sorted(getattr(config, "node_bodies", None) or [])),
            tuple(id(a) for a in (getattr(config, "data_adapters", None) or [])),
            _subkeys("instruments"),
            _subkeys("subscriptions"),
            getattr(config, "venue", None),
            # BARS_LOOKBACK_DAYS controls the served window; changing it must
            # re-resolve so the author reads the new lookback, not a stale one.
            getattr(config, "BARS_LOOKBACK_DAYS", None),
        )

    def _validated_adapters(
        self, config: BaseStrategyConfig | None
    ) -> list[DataAdapter]:
        """The config's data adapters, each verified to be a DataAdapter.

        Rejects at construction (like scheduling bodies are rejected) rather
        than failing on the first due tick after delivery state has already
        advanced. An adapter must expose a callable ``adapt``; a bare object
        is a misdeclaration, not a runtime surprise.
        """
        adapters = list(getattr(config, "data_adapters", None) or [])
        for adapter in adapters:
            if not callable(getattr(adapter, "adapt", None)):
                raise TypeError(
                    "data_adapters entries must implement DataAdapter.adapt("
                    f"events, portfolio); got {type(adapter).__name__}"
                )
        return [a for a in adapters if callable(getattr(a, "adapt", None))]

    def _validate_distinct_subscriptions(self) -> None:
        """Reject two declared subscriptions on the same symbol.

        The author surface reads bars by symbol (``Events.bars(symbol)``), so
        two different cadences on one symbol would silently collapse into a
        single frame and the author body could never see both (spec
        `decision-engine` Typed decision seam / Bar-driven scheduling). A clear
        construction-time error beats silently dropping one cadence's data.
        """
        by_symbol: dict[str, str] = {}
        for sub in self._nodes.resolve_subscriptions.run(
            ResolveSubscriptionsInput(self.strategy)
        ).subscriptions:
            symbol = sub.instrument.symbol
            prev = by_symbol.get(symbol)
            if prev is not None and prev != sub.cadence:
                raise ValueError(
                    f"Strategy {getattr(self.strategy, 'name', '?')!r} declares "
                    f"two subscriptions on symbol {symbol!r} ({prev} and "
                    f"{sub.cadence}) — the author surface keys bars by symbol "
                    "and could never read both cadences; use one cadence per "
                    "symbol."
                )
            by_symbol[symbol] = sub.cadence

    def _reload_declarations(self) -> None:
        """Re-resolve node topology, adapters, and instruments after config change.

        Called when ``_fingerprint_config`` changes between ticks (live config
        adoption). Rebuilds every cache that depends on the declarative fields,
        refreshes the author-body lookback from the current config, and prunes
        the per-subscription delivery state to the newly declared subscriptions
        (dropping keys that are no longer declared). Delivery for a subscription
        that survives the reload is preserved so its bars are not re-presented
        as new history (spec `decision-engine` Signal cache and warm start).
        """
        config = getattr(self.strategy, "config", None)
        self._lookback_days = int(getattr(config, "BARS_LOOKBACK_DAYS", 120))
        self._nodes = resolve_default_nodes(
            dict(getattr(config, "node_bodies", None) or {})
        )
        self._adapters = self._validated_adapters(config)
        self._declared_instruments = tuple(self._collect_declared_instruments())
        self._validate_distinct_subscriptions()
        declared_keys = {
            sub.key()
            for sub in self._nodes.resolve_subscriptions.run(
                ResolveSubscriptionsInput(self.strategy)
            ).subscriptions
        }
        for key in list(self._buffers):
            if key not in declared_keys:
                self._buffers.pop(key, None)
                self._last_delivered.pop(key, None)

    def _collect_declared_instruments(self) -> list[Instrument]:
        """Every typed instrument the strategy declares, de-duplicated.

        Declared instruments and the subscription instruments merge (a
        strategy may trade symbols it only declares, and subscribe to symbols
        it only reads); the same key is kept once so an exit order resolves
        the complete contract even when the position came from a snapshot.
        """
        config = getattr(self.strategy, "config", None)
        insts = list(getattr(config, "instruments", None) or [])
        if not insts:
            insts = list(getattr(self.strategy, "instruments", None) or [])
        infra = [
            sub.instrument
            for sub in self._nodes.resolve_subscriptions.run(
                ResolveSubscriptionsInput(self.strategy)
            ).subscriptions
        ]
        merged = [*insts, *infra]
        out: list[Instrument] = []
        seen: set[tuple] = set()
        for i in merged:
            key = i.key()
            if key not in seen:
                seen.add(key)
                out.append(i)
        return out

    # ─────────────────────────────────────────────────────────────────
    # Warm start (off the decision path)
    # ─────────────────────────────────────────────────────────────────

    def warmup(self, now: datetime.datetime) -> bool:
        """Best-effort, off-path pre-warm of the per-subscription buffers.

        Seeds each declared subscription's window (the same lookback ``decide``
        would read) so the first live bar after market open is served from the
        warmed buffer. Runs off the decision path and emits no monitor events;
        a failure just means the first tick runs cold. Returns True if any
        subscription warmed.
        """
        if self.data_handler is None:
            return False
        get_data = getattr(self.data_handler, "get_data", None)
        if get_data is None:
            return False
        end = pd.Timestamp(now)
        warmed = False
        for sub in self._nodes.resolve_subscriptions.run(
            ResolveSubscriptionsInput(self.strategy)
        ).subscriptions:
            start = end - pd.Timedelta(days=self._lookback_days)
            try:
                window = get_data(sub, start, end)
            except Exception as e:  # warm is best-effort
                self._log.exception("warmup failed for %s: %s", sub.key(), e)
                continue
            if window is not None and not window.empty:
                self._buffers[sub.key()] = window
                warmed = True
                self._last_delivered.setdefault(
                    sub.key(), closed_bar_asof(end, sub.cadence)
                )
        self._prune_buffers()
        return warmed

    # ─────────────────────────────────────────────────────────────────
    # Top-level orchestration (live + backtest entrypoint)
    # ─────────────────────────────────────────────────────────────────

    def process_strategy(
        self,
        strategy: StrategyProtocol,
        now: datetime.datetime | pd.Timestamp,
        venue: Venue,
    ) -> None:
        """Run one processing tick for *strategy* at *now* through *venue*.

        Executes the typed node pipeline in pinned order: resolve
        subscriptions → determine due → gate by the venue's session calendar
        (pinned, never replaceable) → serve closed bars → shape typed events
        + the read-only portfolio → author body ``decide`` → submit to the
        venue → append the decision transcript. Backtest and live traverse the
        same arrows; the venue is the only divergence.
        """
        s_name: str = getattr(strategy, "name", type(strategy).__name__)
        now_ts = pd.Timestamp(now)

        # Live config adoption mutates the strategy's config in place; detect a
        # change to the declarative fields and re-resolve the cached node
        # bodies / adapters / instruments / delivery state atomically before any
        # decision uses stale caches (spec `decision-engine` Signal cache and
        # warm start: config change invalidates state).
        config = getattr(strategy, "config", None)
        if self._fingerprint_config(config) != self._config_fingerprint:
            self._reload_declarations()
            self._config_fingerprint = self._fingerprint_config(config)

        # 1. ResolveSubscriptions — the declared (instrument, datatype, cadence) list.
        subs = self._nodes.resolve_subscriptions.run(
            ResolveSubscriptionsInput(strategy)
        ).subscriptions
        if not subs:
            self._log.warning("[%s] No subscriptions declared — skipping.", s_name)
            return

        # 2. DetermineDue — the due subscriptions for this tick (custom
        # scheduling rule or the cadence default).
        due = self._nodes.determine_due.run(
            DetermineDueInput(
                subscriptions=subs,
                now=now_ts,
                venue=venue,
                last_delivered=self._last_delivered,
            )
        ).due
        if not due:
            return

        # Bar-advance convergence — a custom scheduling rule may return *more*
        # due subscriptions than a closed bar actually advanced (e.g. a 30-min
        # rule on hourly bars). Backtest ticks at subscription bar stamps while
        # live ticks every minute, so a rule that fires between bars would
        # diverge the two environments. Keep the decision grid bar-driven: a
        # due subscription only fires the body when its closed bar-open at
        # *now* advanced past the last delivered one (spec `decision-engine`
        # Custom scheduling node body: a custom rule remains bar-driven).
        due = [
            s
            for s in due
            if self._last_delivered.get(s.key()) is None
            or closed_bar_asof(now_ts, s.cadence) > self._last_delivered[s.key()]
        ]
        if not due:
            return

        # 3. GateBySession — PINNED. A closed session gates only intraday
        # decision bars on this tick; a due daily-or-longer bar still runs
        # (it represents its whole trading session) — see the node body.
        due = self._nodes.gate_by_session.run(
            GateInput(due=due, now=now_ts, venue=venue)
        ).due
        if not due:
            return

        # 4. ServeData — serve the due subscriptions' data windows (bars
        # today; any datatype on the subscription port) into the
        # per-subscription buffers; non-due subscriptions keep their last
        # served frame.
        served = self._nodes.serve_data.run(
            ServeDataInput(
                subscriptions=due,
                now=now_ts,
                venue=venue,
                buffers=self._buffers,
                last_delivered=self._last_delivered,
                lookback_days=self._lookback_days,
                data_handler=self.data_handler,
                log=self._log,
            )
        )
        self._buffers = served.buffers
        self._last_delivered = served.last_delivered
        self._prune_buffers()
        by_symbol = served.by_symbol
        due_keys = served.due_keys

        # 5. ShapeEvents — typed events + the injected read-only portfolio;
        # strategy-declared data adapters feed non-subscription frames in.
        shaped = self._nodes.shape_events.run(
            ShapeEventsInput(
                by_symbol=by_symbol,
                portfolio=self.portfolio,
                starting_equity=self._starting_equity(),
                adapters=self._adapters,
            )
        )

        # 6. Decide — the author body over typed events + the portfolio.
        decided = self._nodes.decide.run(
            DecideInput(
                strategy=strategy,
                events=shaped.events,
                portfolio_view=shaped.portfolio_view,
                monitor_emit=self._monitor_emit,
                strategy_name=s_name,
            )
        )
        decisions: list[Order | ExitIntent] = decided.decisions

        # 7. SubmitDecisions — submit to the venue, report fills.
        cadence = due[0].cadence if hasattr(due[0], "cadence") else "1h"
        fills = self.submit_decisions(venue, decisions, now=now_ts, cadence=cadence)

        # 8. Transcript — deterministic record of this tick.
        record = {
            "now": _iso(now_ts),
            "strategy": s_name,
            "due_subscriptions": [tuple(k) for k in due_keys],
            "decisions": [_item_record(d) for d in decisions],
            "fills": [None if f is None else _fill_record(f) for f in fills],
        }
        self.transcript = self._nodes.transcript.run(
            TranscriptInput(transcript=self.transcript, record=record)
        ).transcript

    def _starting_equity(self) -> float:
        config = getattr(self.strategy, "config", None)
        return float(getattr(config, "INITIAL_CAPITAL", 100_000.0))

    def _prune_buffers(self) -> None:
        """Enforce ``_BUFFER_MAXLEN``: evict the oldest subscription buffer.

        ``_buffers`` is insertion-ordered, so the first key inserted is the
        oldest; dropping it keeps memory bounded when a run widens the
        subscription set, making the max-len contract real rather than claimed.
        """
        while len(self._buffers) > self._BUFFER_MAXLEN:
            oldest = next(iter(self._buffers))
            del self._buffers[oldest]
            self._last_delivered.pop(oldest, None)

    # ─────────────────────────────────────────────────────────────────
    # Order submission to the venue (public seam — delegates to the node)
    # ─────────────────────────────────────────────────────────────────

    def submit_decisions(
        self,
        venue: Venue,
        decisions: list[Order | ExitIntent],
        *,
        now: datetime.datetime | pd.Timestamp | None = None,
        cadence: str | None = None,
    ) -> list[Fill | None]:
        """Submit the author body's decisions to *venue* and report fills.

        Every typed ``Order`` is submitted to the venue's execution client;
        each ``ExitIntent`` is translated into a closing typed ``Order`` for
        the position (opposite side, open quantity) built on the position's
        instrument, then submitted. Returns one reported fill per decision
        item (``None`` for a rejected/gated order). Unknown decision items
        are rejected loudly (logged) and never submitted.
        """
        out = self._nodes.submit_decisions.run(
            SubmitInput(
                venue=venue,
                decisions=decisions,
                strategy=self.strategy,
                now=pd.Timestamp(now) if now is not None else None,
                cadence=cadence,
                log=self._log,
                monitor_emit=self._monitor_emit,
                declared_instruments=self._declared_instruments,
            )
        )
        return out.fills

    def _exit_to_order(self, intent: ExitIntent) -> Order | None:
        """A closing typed ``Order`` for one manage-pass ``ExitIntent``.

        Pinned-node body shared with the pipeline (kept as a stable method so
        callers/tests drive the same translation the pipeline uses).
        """
        return exit_to_order(
            intent,
            self.strategy,
            self._log,
            self._declared_instruments,
        )
