"""Pinned node topology + replaceable-body enforcement (spec `decision-engine`).

The decision path is a typed, acyclic node pipeline whose arrows are frozen
and identical in backtest and live. These tests pin the exact ``NODE_ORDER``
list, assert that only the replaceable nodes accept a config-declared body,
and prove a reordering/override attempt on a pinned node (``GateBySession``)
is rejected at construction with a clear error.
"""

from __future__ import annotations

from typing import cast

import pandas as pd
import pytest

from quant.core.nodes import (
    NODE_ORDER,
    REPLACEABLE_NODES,
    DetermineDueInput,
    DetermineDueNode,
    GateBySessionNode,
    GateInput,
    ResolveSubscriptionsNode,
    SchedulingRuleNode,
    resolve_default_nodes,
)
from quant.data import Datatype, Subscription
from quant.instruments import EquityInstrument
from quant.venue.base import Venue


def test_node_order_is_the_pinned_arrow_list() -> None:
    """The single shared topology for backtest and live — exact, no extras.

    Reordering, adding, or dropping a node here would let the two venues
    diverge; the exact tuple is the parity contract.
    """
    assert NODE_ORDER == (
        "ResolveSubscriptions",
        "DetermineDue",
        "GateBySession",
        "ServeBars",
        "ShapeEvents",
        "Decide",
        "SubmitDecisions",
        "Transcript",
    )


def test_only_determine_due_is_replaceable() -> None:
    """DetermineDue (custom scheduling) is the sole strategy-selectable body.

    ``GateBySession`` carries the venue's session authority and is pinned;
    a strategy must not be able to schedule around a closed market.
    """
    assert frozenset({"DetermineDue"}) == REPLACEABLE_NODES


def test_default_node_map_resolves_every_pinned_step() -> None:
    """The default wiring covers NODE_ORDER exactly, in order."""
    nodes = resolve_default_nodes({})
    assert [nodes.by_name(n) for n in NODE_ORDER]
    assert tuple(nodes.by_name(n).name for n in NODE_ORDER) == NODE_ORDER


def test_default_bodies_are_the_shipped_contract_nodes() -> None:
    """Defaults are the framework-owned shipped contract bodies, not snippets
    of the engine — and they are singletons, stable across resolutions."""
    nodes = resolve_default_nodes({})
    assert isinstance(nodes.resolve_subscriptions, ResolveSubscriptionsNode)
    assert isinstance(nodes.determine_due, DetermineDueNode)
    assert isinstance(nodes.gate_by_session, GateBySessionNode)
    assert (
        resolve_default_nodes({}).resolve_subscriptions is nodes.resolve_subscriptions
    )
    assert resolve_default_nodes({}).gate_by_session is nodes.gate_by_session
    assert resolve_default_nodes({}).determine_due is nodes.determine_due


def test_replaceable_node_accepts_custom_body() -> None:
    """A config-declared DetermineDue rule is adapted to the pinned node
    contract (SchedulingRuleNode) and replaces the default in the wiring."""

    class _CustomRule:
        def due(self, subscriptions, now, venue, last_delivered):
            del subscriptions, now, venue, last_delivered
            return []

    assert isinstance(
        resolve_default_nodes({"DetermineDue": _CustomRule()}).determine_due,
        SchedulingRuleNode,
    )


def test_pinned_node_override_is_rejected() -> None:
    """An override attempt on GateBySession is rejected with a clear error."""
    with pytest.raises(ValueError, match=r"GateBySession.*not replaceable"):
        resolve_default_nodes({"GateBySession": object()})


def test_unknown_node_override_is_rejected() -> None:
    """A name outside NODE_ORDER is rejected (no invented nodes/edges)."""
    with pytest.raises(ValueError, match="not replaceable"):
        resolve_default_nodes({"FantasyNode": object()})


def test_engine_rejects_gate_override_at_construction() -> None:
    """Construction-time rejection (spec `Session gate authority is pinned`).

    A strategy config declaring ``node_bodies`` for a pinned node must fail
    when the engine wires its pipeline, before any tick runs.
    """
    from quant.core.engine import TradingEngine
    from quant.utils.strategy_config import BaseStrategyConfig

    spy = EquityInstrument(symbol="SPY", venue="backtest")
    sub = Subscription(instrument=spy, datatype=Datatype.BARS, cadence="1h")

    class _Strat:
        name = "gate_override_strategy"
        venue = "backtest"
        config = BaseStrategyConfig(
            PRE_LOAD_DAYS=5,
            INITIAL_CAPITAL=100_000.0,
            MAX_CONCURRENT_POSITIONS=1,
            STOP_LOSS_PERCENT=0.05,
            TAKE_PROFIT_PERCENT=-1.0,
            USE_TRAIL_LOSS=False,
            MAX_HOLDING_MINUTES=60 * 24 * 30,
            MIN_SIGNAL_CONFIDENCE=0.0,
            BASE_SLIPPAGE_FACTOR=0.0,
            instruments=[spy],
            subscriptions=[sub],
            venue="backtest",
            node_bodies={"GateBySession": object()},
        )

        def decide(self, events, portfolio):  # pragma: no cover - never reached
            del events, portfolio
            return []

    with pytest.raises(ValueError, match=r"GateBySession.*not replaceable"):
        TradingEngine(_Strat())  # type: ignore[arg-type]  # structural probe strategy


def _determine_due_input(
    *, sub: Subscription, now: pd.Timestamp, last_delivered: dict[tuple, pd.Timestamp]
) -> DetermineDueInput:
    """A typed DetermineDue frame over an inert probe venue."""
    return DetermineDueInput(
        subscriptions=[sub],
        now=now,
        venue=cast("Venue", object()),
        last_delivered=last_delivered,
    )


def test_determine_due_default_matches_cadence_advance() -> None:
    """The default body serves a subscription only when its cadence advanced.

    A subscription that never delivered is due; one whose last delivered
    bar-open equals ``closed_bar_asof(now)`` is not due again.
    """
    from quant.utils.time import closed_bar_asof

    spy = EquityInstrument(symbol="SPY", venue="backtest")
    sub = Subscription(instrument=spy, datatype=Datatype.BARS, cadence="1h")
    now = pd.Timestamp("2024-01-02 14:00")

    node = DetermineDueNode()
    # Never delivered -> due.
    first = node.run(_determine_due_input(sub=sub, now=now, last_delivered={}))
    assert first.due == [sub]

    # Just delivered this cadence's closed bar -> not due again.
    prev = {sub.key(): closed_bar_asof(now, sub.cadence)}
    second = node.run(_determine_due_input(sub=sub, now=now, last_delivered=prev))
    assert second.due == []


def test_gate_filter_matches_session_semantics() -> None:
    """The pinned gate filters intraday due subs only at a closed venue.

    A daily-or-longer bar represents its whole session and is never gated by
    intraday hours; an intraday bar at a closed venue is dropped.
    """
    spy = EquityInstrument(symbol="SPY", venue="backtest")
    aapl = EquityInstrument(symbol="AAPL", venue="backtest")
    hour = Subscription(instrument=spy, datatype=Datatype.BARS, cadence="1h")
    day = Subscription(instrument=aapl, datatype=Datatype.BARS, cadence="1d")
    now = pd.Timestamp("2024-01-02 13:00")

    class _ClosedVenue:
        id = "closed"

        def is_open_at(self, now_):
            del now_
            return False

    gated = GateBySessionNode().run(
        GateInput(due=[hour, day], now=now, venue=cast("Venue", _ClosedVenue()))
    )
    assert gated.due == [day]  # intraday dropped, daily kept

    def _open_venue(is_open):
        class _V:
            id = "open"

            def is_open_at(self, now_):
                del now_
                return is_open

        return _V()

    open_gate = GateBySessionNode().run(
        GateInput(due=[hour, day], now=now, venue=cast("Venue", _open_venue(True)))
    )
    assert open_gate.due == [hour, day]
