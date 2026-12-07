"""Typed, acyclic decision pipeline nodes (spec `decision-engine`).

The engine's decision path is a fixed sequence of named nodes with typed
``run(inputs) -> outputs`` contracts, executed in a pinned order shared
byte-for-byte by backtest and live. The topology — the arrows — is frozen
(``NODE_ORDER``); only the *bodies* of the replaceable nodes are
strategy-selectable: ``DetermineDue`` (custom scheduling) and the data
adapters at the ``ServeData`` → ``ShapeEvents`` seam. ``GateBySession`` is
pinned: the venue's session calendar is never strategy-replaceable.

Every frame in this module is a frozen dataclass with concrete fields — no
``Any`` and no ``None``-able values on the decision path. Plumbing that is
intrinsically optional (an engine constructed without a data handler or
portfolio) stays on the engine and is resolved into a concrete frame before
a node runs.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

import pandas as pd

from quant.data.subscription import Subscription
from quant.instruments.base import Instrument
from quant.observability import MonitorEmit, Span, SpanName
from quant.order import Order, make_order
from quant.portfolio import Portfolio as _Portfolio
from quant.portfolio import Side
from quant.portfolio.base import Fill, Position
from quant.portfolio.portfolio import _ReadOnlyPortfolio
from quant.strategies.base import (  # layering-ok (author items the engine routes)
    ExitIntent,
)
from quant.utils.time import closed_bar_asof, is_daily_cadence
from quant.venue.base import DataSourceProtocol, Venue

if TYPE_CHECKING:
    from quant.core.protocols import StrategyProtocol

__all__ = [
    "BUFFER_MAXLEN",
    "NODE_ORDER",
    "REPLACEABLE_NODES",
    "DataAdapter",
    "Events",
    "Node",
    "NodeInput",
    "NodeOutput",
    "PipelineNodes",
    "SchedulingRule",
    "SchedulingRuleNode",
    "exit_to_order",
    "resolve_default_nodes",
]


# ────────────────────────────────────────────────────────────────────────────
# Pinned topology — the single shared arrow list for backtest and live
# ────────────────────────────────────────────────────────────────────────────

NODE_ORDER: tuple[str, ...] = (
    "ResolveSubscriptions",
    "DetermineDue",
    "GateBySession",
    "ServeData",
    "ShapeEvents",
    "Decide",
    "SubmitDecisions",
    "Transcript",
)

#: Node names a strategy MAY replace via ``config.node_bodies``. Everything
#: else in ``NODE_ORDER`` is pinned; an override attempt is rejected at
#: construction (spec `decision-engine` Session gate authority / Node pipeline
#: with pinned topology).
REPLACEABLE_NODES: frozenset[str] = frozenset({"DetermineDue"})

#: Max per-subscription buffers kept (bounded map keyed by subscription).
BUFFER_MAXLEN: int = 64


# ────────────────────────────────────────────────────────────────────────────
# Node contract — typed frames + a single run() per node
# ────────────────────────────────────────────────────────────────────────────


class NodeInput(Protocol):
    """Marker for a typed node input frame (each node defines its own)."""


class NodeOutput(Protocol):
    """Marker for a typed node output frame (each node defines its own)."""


class Node(Protocol):
    """One pipeline step with a typed ``run(inputs) -> outputs`` contract.

    The concrete node classes (``ResolveSubscriptionsNode`` etc.) declare
    their own typed ``run`` pairs and the engine pins each to a typed
    reference via ``PipelineNodes``, so callers see concrete output fields —
    no ``Any`` on the decision path. This structural umbrella exists for
    topology walks (the pinned ``NODE_ORDER``) and for a unified view of the
    named steps; it carries no runtime behavior.
    """

    name: str


# ────────────────────────────────────────────────────────────────────────────
# Author-facing typed surface (spec `decision-engine` Typed decision seam)
# ────────────────────────────────────────────────────────────────────────────


class Events:
    """Typed event stream delivered to the author body on one processing tick.

    Due-only by design: the stream carries the closed-bar frames of the
    subscriptions whose cadence advanced on this tick (``process_strategy``
    serves exactly the due subscriptions). A subscription that closed no new
    bar since the previous tick is absent, and ``events.bars(symbol)``
    returns an **empty frame** for it — never ``None`` — so the author body
    must check ``.empty`` rather than ``is None``. ``events.bars()`` with no
    argument returns the lone due frame, or a dict keyed by symbol when
    several subscriptions advanced. Strategy-declared data adapters add
    typed non-subscription frames readable through ``events.data(feed)``.
    """

    def __init__(
        self,
        buffers: dict[str, pd.DataFrame],
        feeds: dict[str, pd.DataFrame] | None = None,
    ) -> None:
        # ``buffers`` is the due subscription frames keyed by symbol (built by
        # the ShapeEvents node), not the engine's full per-key cache.
        self._buffers = buffers
        self._feeds = feeds or {}

    def bars(self, symbol: str | None = None) -> pd.DataFrame | dict[str, pd.DataFrame]:
        """Closed adjusted due frames; empty frame (never ``None``) for a non-advanced symbol."""
        if symbol is None:
            if len(self._buffers) == 1:
                return next(iter(self._buffers.values()))
            return dict(self._buffers)
        return self._buffers.get(symbol, pd.DataFrame())

    def data(self, feed: str) -> pd.DataFrame:
        """Typed non-subscription frame for *feed*, or an empty frame when the
        adapter produced no frame for it this tick (never ``None``)."""
        return self._feeds.get(feed, pd.DataFrame())

    def feeds(self) -> tuple[str, ...]:
        """The feed names this tick's adapters contributed (empty when none)."""
        return tuple(self._feeds)


# ────────────────────────────────────────────────────────────────────────────
# Per-node input/output frames (frozen, concrete — no optionals on the path)
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ResolveSubscriptionsInput:
    strategy: StrategyProtocol


@dataclass(frozen=True)
class ResolveSubscriptionsOutput:
    subscriptions: list[Subscription]


@dataclass(frozen=True)
class DetermineDueInput:
    subscriptions: list[Subscription]
    now: pd.Timestamp
    venue: Venue
    #: Bar-open last served per subscription key — the engine-owned cache
    #: threaded into the node so a scheduling rule is a pure function of it.
    last_delivered: dict[tuple, pd.Timestamp]


@dataclass(frozen=True)
class DetermineDueOutput:
    due: list[Subscription]


@dataclass(frozen=True)
class GateInput:
    due: list[Subscription]
    now: pd.Timestamp
    venue: Venue


@dataclass(frozen=True)
class GateOutput:
    due: list[Subscription]


@dataclass(frozen=True)
class ServeDataInput:
    subscriptions: list[Subscription]  # the due subscriptions to serve
    now: pd.Timestamp
    venue: Venue
    buffers: dict[tuple, pd.DataFrame]
    last_delivered: dict[tuple, pd.Timestamp]
    lookback_days: int
    data_handler: DataSourceProtocol | None
    log: logging.Logger


@dataclass(frozen=True)
class ServeDataOutput:
    buffers: dict[tuple, pd.DataFrame]
    last_delivered: dict[tuple, pd.Timestamp]
    by_symbol: dict[str, pd.DataFrame]
    due_keys: list[tuple]


@dataclass(frozen=True)
class ShapeEventsInput:
    by_symbol: dict[str, pd.DataFrame]
    portfolio: _Portfolio | None
    starting_equity: float
    adapters: list[DataAdapter]


@dataclass(frozen=True)
class ShapeEventsOutput:
    events: Events
    portfolio_view: _ReadOnlyPortfolio


@dataclass(frozen=True)
class DecideInput:
    strategy: StrategyProtocol
    events: Events
    portfolio_view: _ReadOnlyPortfolio
    monitor_emit: MonitorEmit | None
    strategy_name: str


@dataclass(frozen=True)
class DecideOutput:
    decisions: list[Order | ExitIntent]


@dataclass(frozen=True)
class SubmitInput:
    venue: Venue
    decisions: list[Order | ExitIntent]
    strategy: StrategyProtocol
    now: pd.Timestamp | None
    cadence: str | None
    log: logging.Logger
    monitor_emit: MonitorEmit | None
    #: Strategy-declared typed instruments, resolved once by the engine and
    #: threaded in so exit-to-order resolution never re-derives them.
    declared_instruments: tuple[Instrument, ...]


@dataclass(frozen=True)
class SubmitOutput:
    fills: list[Fill | None]


@dataclass(frozen=True)
class TranscriptInput:
    transcript: list[dict]
    record: dict


@dataclass(frozen=True)
class TranscriptOutput:
    transcript: list[dict]


# ────────────────────────────────────────────────────────────────────────────
# Replaceable-seam protocols (spec `decision-engine` Custom scheduling /
# Non-subscription data adapter)
# ────────────────────────────────────────────────────────────────────────────


@runtime_checkable
class SchedulingRule(Protocol):
    """A strategy-declared ``DetermineDue`` body (custom scheduling rule).

    A pure function of (declared subscriptions, now, venue calendar,
    last-delivered state) that decides *which* subscriptions are candidates
    on this tick. A custom rule may implement an uneven/non-calendar
    cadence (e.g. session-open plus fixed marks), but the engine still
    converges its candidates onto the closed-bar grid: a subscription only
    fires the author body when a bar of its declared cadence actually closed
    since the last delivery (same bar-driven invariant as the default — see
    `TradingEngine.process_strategy`). So a rule cannot be *finer* than the
    subscription's cadence; choose the subscription cadence to match the
    marks you want (a 30-minute rule needs a 30-minute subscription, not an
    hourly one). Stays bar-driven: no data fetches, no wall-clock reads, no
    ad-hoc clocks on the decision path.
    """

    def due(
        self,
        subscriptions: list[Subscription],
        now: pd.Timestamp,
        venue: Venue,
        last_delivered: dict[tuple, pd.Timestamp],
    ) -> list[Subscription]:
        raise NotImplementedError


@runtime_checkable
class DataAdapter(Protocol):
    """A strategy-declared adapter body for non-subscription data.

    Receives the typed events surface and the injected read-only portfolio —
    the same deterministic inputs every node sees — and returns typed frames
    keyed by feed name that the author body reads via ``events.data(feed)``.
    Runs identically in backtest and live; must not read data outside its
    inputs.
    """

    def adapt(self, events: Events, portfolio: object) -> dict[str, pd.DataFrame]:
        raise NotImplementedError


# ────────────────────────────────────────────────────────────────────────────
# Default node bodies — verbatim extractions of the engine's inline logic
# ────────────────────────────────────────────────────────────────────────────


class ResolveSubscriptionsNode:
    """Default body: the strategy's declared ``(instrument, datatype, cadence)`` list.

    Config is the source of truth, falling back to the strategy class/all
    instance attributes (the declarative ``Strategy`` base surface).
    """

    name = "ResolveSubscriptions"

    def run(self, inputs: ResolveSubscriptionsInput) -> ResolveSubscriptionsOutput:
        config = getattr(inputs.strategy, "config", None)
        subs = list(getattr(config, "subscriptions", None) or [])
        if not subs:
            subs = list(getattr(inputs.strategy, "subscriptions", None) or [])
        return ResolveSubscriptionsOutput(subscriptions=subs)


class DetermineDueNode:
    """Default body: subscriptions whose cadence advanced past the last served bar.

    A subscription is due when ``closed_bar_asof(now, cadence)`` is newer
    than the last bar-open already delivered, or it has never delivered — so
    manage-only ticks naturally skip subscriptions that have not closed a new
    bar (no signal fetches, per spec `decision-engine`).
    """

    name = "DetermineDue"

    def run(self, inputs: DetermineDueInput) -> DetermineDueOutput:
        due: list[Subscription] = []
        for sub in inputs.subscriptions:
            last_closed = closed_bar_asof(inputs.now, sub.cadence)
            prev = inputs.last_delivered.get(sub.key())
            if prev is None or last_closed > prev:
                due.append(sub)
        return DetermineDueOutput(due=due)


class GateBySessionNode:
    """Pinned body: the venue-session gate (never strategy-replaceable).

    An intraday decision tick outside the venue's session hours does not run
    new entries. A daily-cadence decision bar represents its whole trading
    session (stamped at session midnight), so it is never gated by intraday
    session hours — a mixed strategy (e.g. 1h + 1d) still serves its daily
    bar on a closed minute tick instead of dropping the whole tick.
    """

    name = "GateBySession"

    def run(self, inputs: GateInput) -> GateOutput:
        due = inputs.due
        intraday_due = [s for s in due if not is_daily_cadence(s.cadence)]
        is_open = getattr(inputs.venue, "is_open_at", None)
        if intraday_due and callable(is_open) and not is_open(inputs.now):
            due = [s for s in due if is_daily_cadence(s.cadence)]
        return GateOutput(due=due)


class ServeDataNode:
    """Default body: serve each due subscription's data window.

    "Data" is the generic port term — a subscription is
    ``(instrument, datatype, cadence)`` and ``bars`` is only today's shipped
    datatype (option quotes and other feeds slot in without renaming this
    node). Reads through the venue's wired data source (or the engine's
    handler) ``get_data(subscription, start, end)``; out-of-range/empty
    windows return an empty frame without raising. Returns the updated
    per-subscription buffers, the advanced last-delivered map, and the due
    frames keyed by symbol for the author surface.
    """

    name = "ServeData"

    def run(self, inputs: ServeDataInput) -> ServeDataOutput:
        buffers = dict(inputs.buffers)
        last_delivered = dict(inputs.last_delivered)
        by_symbol: dict[str, pd.DataFrame] = {}
        due_keys: list[tuple] = []
        for sub in inputs.subscriptions:
            key = sub.key()
            frame = self._serve_window(
                sub,
                inputs.now,
                inputs.venue,
                inputs.lookback_days,
                inputs.data_handler,
                inputs.log,
            )
            buffers[key] = frame
            last_delivered[key] = closed_bar_asof(inputs.now, sub.cadence)
            due_keys.append(key)
            by_symbol[sub.instrument.symbol] = frame
        return ServeDataOutput(
            buffers=buffers,
            last_delivered=last_delivered,
            by_symbol=by_symbol,
            due_keys=due_keys,
        )

    def _serve_window(
        self,
        sub: Subscription,
        now: pd.Timestamp,
        venue: Venue,
        lookback_days: int,
        data_handler: DataSourceProtocol | None,
        log: logging.Logger,
    ) -> pd.DataFrame:
        """Serve *sub*'s closed adjusted bars through ``closed_bar_asof(now)``.

        Reads through the venue's wired data source (or the engine's handler)
        get_data(subscription, start, end); out-of-range/empty windows return
        an empty frame without raising.
        """
        end = closed_bar_asof(now, sub.cadence)
        start = end - pd.Timedelta(days=lookback_days)
        source = getattr(venue, "data_source", None) or data_handler
        get_data = getattr(source, "get_data", None)
        if get_data is None:
            get_data = getattr(data_handler, "get_data", None)
        if get_data is None:
            return pd.DataFrame()
        try:
            window = get_data(sub, start, end)
        except Exception as e:  # pragma: no cover - defensive boundary
            log.exception(
                "[%s] data source error serving %s: %s", venue.id, sub.key(), e
            )
            return pd.DataFrame()
        if window is None:
            return pd.DataFrame()
        return window if isinstance(window, pd.DataFrame) else pd.DataFrame()


class ShapeEventsNode:
    """Default body: build the typed ``Events`` surface + the read-only portfolio.

    The portfolio injected to the author body is always a constructed
    read-only view (never ``None``); when the engine has no portfolio wired, a
    default account at the strategy's starting equity is constructed. Run the
    strategy-declared data adapters and merge their feed frames into the
    events surface.
    """

    name = "ShapeEvents"

    def run(self, inputs: ShapeEventsInput) -> ShapeEventsOutput:
        if inputs.portfolio is None:
            portfolio = _Portfolio(starting_equity=inputs.starting_equity)
        else:
            portfolio = inputs.portfolio
        portfolio_view = portfolio.read_only()
        events = Events(inputs.by_symbol)
        feeds: dict[str, pd.DataFrame] = {}
        for adapter in inputs.adapters:
            feeds.update(adapter.adapt(events, portfolio_view) or {})
        if feeds:
            events = Events(inputs.by_symbol, feeds=feeds)
        return ShapeEventsOutput(events=events, portfolio_view=portfolio_view)


class DecideNode:
    """The author body seam: ``strategy.decide(events, portfolio_view)``.

    The single decision function both environments drive; returns typed
    ``Order``/``ExitIntent`` items (never untyped signal strings). Author
    body errors fail this tick loudly (logged + monitored), not silently.
    """

    name = "Decide"

    def run(self, inputs: DecideInput) -> DecideOutput:
        with Span(
            SpanName.DECIDE,
            emit=inputs.monitor_emit,
            event={"kind": "decide", "strategy": inputs.strategy_name},
        ):
            decisions = list(
                inputs.strategy.decide(inputs.events, inputs.portfolio_view) or []
            )
        return DecideOutput(decisions=decisions)


class SubmitDecisionsNode:
    """Default body: submit every typed decision item to the venue's client.

    Every typed ``Order`` is submitted; each ``ExitIntent`` is translated
    into a closing typed ``Order`` for the position (opposite side, open
    quantity) built on the position's instrument, then submitted. Returns one
    reported fill per decision item (``None`` for a rejected/gated order).
    Unknown decision items are rejected loudly — logged + surfaced through
    telemetry — and never submitted (spec `decision-engine` Typed decision
    seam).
    """

    name = "SubmitDecisions"

    def run(self, inputs: SubmitInput) -> SubmitOutput:
        execution_client = (
            getattr(inputs.venue, "execution_client", None) or inputs.venue
        )
        submit = getattr(execution_client, "submit", None)
        if submit is None:
            inputs.log.warning(
                "[%s] venue %s has no execution_client.submit — skipping decisions",
                getattr(inputs.strategy, "name", "?"),
                getattr(inputs.venue, "id", str(inputs.venue)),
            )
            return SubmitOutput(fills=[None] * len(inputs.decisions))

        fills: list[Fill | None] = []
        for item in inputs.decisions:
            if isinstance(item, ExitIntent):
                order = self._exit_to_order(item, inputs)
                if order is None:
                    fills.append(None)
                    continue
            elif isinstance(item, Order):
                order = item
            else:
                # Not a typed decision item: loud rejection, never submitted.
                inputs.log.error(
                    "[%s] author body returned untyped decision item %r — "
                    "rejected for this tick (only Order/ExitIntent are supported)",
                    getattr(inputs.strategy, "name", "?"),
                    item,
                )
                # Surface the rejection through telemetry too, so live
                # monitoring can detect invalid author output (not just the
                # console/file logger). DecideNode's timing event carries no
                # rejection detail, so emit a dedicated event here.
                if inputs.monitor_emit is not None:
                    inputs.monitor_emit(
                        {
                            "kind": "decision_rejected",
                            "strategy": getattr(inputs.strategy, "name", "?"),
                            "item": str(item),
                        }
                    )
                fills.append(None)
                continue
            fills.append(submit(order, now=inputs.now, cadence=inputs.cadence))
        return SubmitOutput(fills=fills)

    def _exit_to_order(self, intent: ExitIntent, inputs: SubmitInput) -> Order | None:
        """A closing typed ``Order`` for one manage-pass ``ExitIntent``.

        Node-local thin wrapper; the shared translation body is
        :func:`exit_to_order` so the engine's public ``_exit_to_order`` and the
        pipeline translate exits through the exact same code path.
        """
        return exit_to_order(
            intent,
            inputs.strategy,
            inputs.log,
            inputs.declared_instruments,
        )


class TranscriptNode:
    """Default body: append one deterministic decision record to the transcript.

    The record carries the event stream identity, the author body's typed
    decisions, and the venue's effects (fills), so replay of (event stream +
    strategy body + venue) reproduces identical decisions.
    """

    name = "Transcript"

    def run(self, inputs: TranscriptInput) -> TranscriptOutput:
        # Append in place (and return the same list) so a long run stays
        # amortized O(1) per tick and callers holding the engine's transcript
        # list keep seeing new records — copying ``[*old, record]`` each tick
        # would be O(n) per tick, O(n^2) over a run.
        inputs.transcript.append(inputs.record)
        return TranscriptOutput(transcript=inputs.transcript)


# ────────────────────────────────────────────────────────────────────────────
# Default-node assembly — the engine consumes NODE_ORDER to wire its pipeline
# ────────────────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PipelineNodes:
    """The typed pipeline wiring for one engine (spec `decision-engine`).

    Each field is the concrete default node body or a ``SchedulingRuleNode``
    adapter wrapping a strategy-declared custom rule. Concrete per-node types
    keep the ``run`` output fields visible at the call site — no ``Any`` and
    no dictionary lookups on the decision path.
    """

    resolve_subscriptions: ResolveSubscriptionsNode
    determine_due: DetermineDueNode
    gate_by_session: GateBySessionNode
    serve_data: ServeDataNode
    shape_events: ShapeEventsNode
    decide: DecideNode
    submit_decisions: SubmitDecisionsNode
    transcript: TranscriptNode

    def by_name(self, name: str) -> Node:
        """One node by its pinned name (topology walks / trace tooling)."""
        by_name = {
            "ResolveSubscriptions": self.resolve_subscriptions,
            "DetermineDue": self.determine_due,
            "GateBySession": self.gate_by_session,
            "ServeData": self.serve_data,
            "ShapeEvents": self.shape_events,
            "Decide": self.decide,
            "SubmitDecisions": self.submit_decisions,
            "Transcript": self.transcript,
        }
        return cast("Node", by_name[name])


#: Module-level singletons: the shipped contract bodies. Identity stability
#: matters — the topology tests pin that every engine wires *these* bodies for
#: the pinned nodes, never ad-hoc copies. Keyed loosely (``Any``) so the
#: override resolution can narrow each entry to its concrete node type.
_DEFAULT_BODIES: dict[str, Any] = {
    "ResolveSubscriptions": ResolveSubscriptionsNode(),
    "DetermineDue": DetermineDueNode(),
    "GateBySession": GateBySessionNode(),
    "ServeData": ServeDataNode(),
    "ShapeEvents": ShapeEventsNode(),
    "Decide": DecideNode(),
    "SubmitDecisions": SubmitDecisionsNode(),
    "Transcript": TranscriptNode(),
}


def exit_to_order(
    intent: ExitIntent,
    strategy: StrategyProtocol,
    log: logging.Logger,
    declared_instruments: tuple[Instrument, ...],
) -> Order | None:
    """A closing typed ``Order`` for one manage-pass ``ExitIntent``.

    Shared by the ``SubmitDecisions`` node and the engine's public
    ``submit_decisions``/``_exit_to_order`` surface: prefer the
    strategy-declared resolution (it carries the complete contract —
    multiplier, tick size, margin). A snapshot- or dict-recovered position
    only holds an identity; its reconstructed instrument may be a bare
    placeholder without those facts, so it is a fallback, never the first
    choice when the strategy declares the symbol.
    """
    position = intent.position
    if position is None:
        return None
    instrument = _instrument_for(position, declared_instruments)
    if instrument is None:
        instrument = position.instrument
    if instrument is None:
        log.warning(
            "[%s] exit intent %s has no instrument — skipping exit",
            getattr(strategy, "name", "?"),
            intent,
        )
        return None
    direction = int(getattr(position, "direction", 1) or 1)
    side = Side.SELL if direction > 0 else Side.BUY
    qty = float(getattr(position, "qty", 0.0) or 0.0)
    if qty <= 0:
        return None
    return make_order(instrument, side, qty, strategy=intent.strategy)


def _instrument_for(
    position: Position,
    declared_instruments: tuple[Instrument, ...],
) -> Instrument | None:
    """Resolve a position's typed instrument from the strategy declarations."""
    symbol = position.symbol
    if not symbol:
        return None
    for inst in declared_instruments:
        if inst.symbol == symbol:
            return inst
    return None


class SchedulingRuleNode(DetermineDueNode):
    """A strategy-declared custom scheduling rule, adapted to the node seam.

    ``DetermineDue`` is the one replaceable node; its replacement is a pure
    ``SchedulingRule`` (see :class:`SchedulingRule`). This adapter exposes the
    same ``run(inputs) -> outputs`` contract as the default body, so the
    pipeline and its typed output frame never change shape.
    """

    name = "DetermineDue"

    def __init__(self, rule: SchedulingRule) -> None:
        self._rule = rule

    def run(self, inputs: DetermineDueInput) -> DetermineDueOutput:
        return DetermineDueOutput(
            due=self._rule.due(
                subscriptions=inputs.subscriptions,
                now=inputs.now,
                venue=inputs.venue,
                last_delivered=inputs.last_delivered,
            )
        )


def resolve_default_nodes(node_bodies: dict[str, Any]) -> PipelineNodes:
    """The typed pipeline wiring for one engine, defaults + config overrides.

    Only ``REPLACEABLE_NODES`` may be overridden; any other name in
    ``node_bodies`` (e.g. ``GateBySession``) is rejected here with a clear
    error — the venue-session gate is pinned and never strategy-selectable.
    A ``DetermineDue`` override must be a ``SchedulingRule``; it is wrapped in
    a ``SchedulingRuleNode`` so the typed output frame never changes.
    """
    bodies: dict[str, Any] = dict(_DEFAULT_BODIES)
    for name, body in node_bodies.items():
        if name not in REPLACEABLE_NODES:
            raise ValueError(
                f"Node {name!r} is not replaceable; replaceable nodes are: "
                f"{sorted(REPLACEABLE_NODES)}"
            )
        if name == "DetermineDue" and not isinstance(body, DetermineDueNode):
            if not isinstance(body, SchedulingRule):
                raise TypeError(
                    "DetermineDue override must be a SchedulingRule (a pure "
                    "function of subscriptions, now, venue, last_delivered); "
                    f"got {type(body).__name__}"
                )
            body = SchedulingRuleNode(body)
        bodies[name] = body
    return PipelineNodes(
        resolve_subscriptions=bodies["ResolveSubscriptions"],
        determine_due=bodies["DetermineDue"],
        gate_by_session=bodies["GateBySession"],
        serve_data=bodies["ServeData"],
        shape_events=bodies["ShapeEvents"],
        decide=bodies["Decide"],
        submit_decisions=bodies["SubmitDecisions"],
        transcript=bodies["Transcript"],
    )
