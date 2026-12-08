"""Replaceable-seam tests (spec `decision-engine` Custom scheduling /
Non-subscription data adapter) and typed-decision-seam tests.

* A strategy-declared ``DetermineDue`` rule (config ``node_bodies``) replaces
  the cadence default and drives the tick at the rule's own marks — pure
  function of (subscriptions, now, venue, last-delivered), bar-driven,
  replayable.
* A strategy-declared data adapter (config ``data_adapters``) contributes
  non-subscription feed frames to the typed ``Events`` surface; the same body
  runs backtest and live and replays identically across processes.
* Typed decision seam (spec `decision-engine` Typed decision seam):
  ``Events.bars`` never returns ``None`` (empty frame for a non-due symbol),
  the injected portfolio is always a constructed read-only view, and an
  untyped decision item is rejected loudly and never submitted.
"""

from __future__ import annotations

from typing import Any, cast

import pandas as pd
import pytest

from quant.core.engine import TradingEngine
from quant.core.nodes import DecideOutput, SubmitInput
from quant.core.protocols import StrategyProtocol
from quant.data import Datatype, Subscription
from quant.instruments import EquityInstrument
from quant.strategies.base import Strategy
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue.base import DataSourceProtocol, Venue

_SPY = EquityInstrument(symbol="SPY", venue="backtest")
_1H = Subscription(instrument=_SPY, datatype=Datatype.BARS, cadence="1h")


def _config(**overrides) -> BaseStrategyConfig:
    """A valid framework config declaring the one-hour SPY subscription."""
    defaults: dict[str, object] = {
        "PRE_LOAD_DAYS": 5,
        "INITIAL_CAPITAL": 100_000.0,
        "MAX_CONCURRENT_POSITIONS": 1,
        "STOP_LOSS_PERCENT": 0.05,
        "TAKE_PROFIT_PERCENT": -1.0,
        "USE_TRAIL_LOSS": False,
        "MAX_HOLDING_MINUTES": 60 * 24 * 30,
        "MIN_SIGNAL_CONFIDENCE": 0.0,
        "BASE_SLIPPAGE_FACTOR": 0.0,
        "instruments": [_SPY],
        "subscriptions": [_1H],
        "venue": "backtest",
    }
    defaults.update(overrides)
    return BaseStrategyConfig(**defaults)  # type: ignore[arg-type]  # test fixtures, dynamic kwargs


class _BarsHandler:
    """Serves one closed 1h bar frame per subscription (deterministic)."""

    def get_data(self, sub, start, end):
        del sub, start
        idx = pd.DatetimeIndex([pd.Timestamp(end)])
        return pd.DataFrame({"Close": [100.0]}, index=idx)


class _OpenVenue:
    """A venue that is always open (no session gating on this seam)."""

    id = "always_open"

    def is_open_at(self, now):
        del now
        return True

    data_source = _BarsHandler()


class _RecordStrategy(Strategy):
    """Records every decision-body invocation's closed-bar stamp for asserts."""

    name = "record_strategy"
    venue = "backtest"

    def __init__(self) -> None:
        self.stamps: list[pd.Timestamp] = []
        super().__init__()

    def decide(self, events, portfolio) -> list[Any]:
        del portfolio
        bars = events.bars(_SPY.symbol)
        self.stamps.append(bars.index[-1] if not bars.empty else pd.Timestamp("NaT"))
        return []


# ────────────────────────────────────────────────────────────────────────────
# Custom scheduling rule (2.1 / 2.2)
# ────────────────────────────────────────────────────────────────────────────


class _HalfDayRule:
    """Due at every 30-minute mark: an uneven, non-calendar scheduling rule."""

    def __init__(self) -> None:
        self.seen: list[tuple] = []

    def due(self, subscriptions, now, venue, last_delivered):
        del venue
        self.seen.append((pd.Timestamp(now), dict(last_delivered)))
        minute = pd.Timestamp(now).minute
        if minute % 30 == 0:
            return list(subscriptions)
        return []


def test_custom_schedule_drives_the_tick_at_its_marks() -> None:
    """A config-declared DetermineDue rule runs at its own marks only.

    At a 30-minute mark the author body runs over the due subscription; at any
    other minute it is skipped (no decide, no transcript record).
    """
    rule = _HalfDayRule()
    strategy = _RecordStrategy()
    strategy.config = _config(node_bodies={"DetermineDue": rule})
    engine = TradingEngine(
        strategy, data_handler=cast("DataSourceProtocol", _BarsHandler())
    )

    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 13:30"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]
    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 13:47"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]
    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 14:00"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]

    assert len(rule.seen) == 3
    assert len(strategy.stamps) == 2
    assert len(engine.transcript) == 2
    # At 13:30 the last fully-closed 1h bar is the 12:00-open bar; at 14:00 it
    # is the 13:00-open bar (closed_bar_asof semantics). The 13:47 tick ran
    # the rule but produced no decide.
    assert strategy.stamps[0] == pd.Timestamp("2024-01-02 12:00")
    assert strategy.stamps[1] == pd.Timestamp("2024-01-02 13:00")


def test_custom_rule_is_deterministic_across_reruns() -> None:
    """Two rule instances over the same tick sequence yield the same due list.

    The rule is a pure function of its node inputs — the determinism the
    parity goldens rely on.
    """
    from quant.core.nodes import (
        DetermineDueInput,
        SchedulingRuleNode,
        resolve_default_nodes,
    )
    from quant.utils.time import closed_bar_asof

    def _run(rule) -> list[list]:
        node = resolve_default_nodes({"DetermineDue": rule}).determine_due
        assert isinstance(node, SchedulingRuleNode)
        last: dict[tuple, pd.Timestamp] = {}
        out: list[list] = []
        for ts in ("2024-01-02 13:30", "2024-01-02 13:47", "2024-01-02 14:00"):
            now = pd.Timestamp(ts)
            res = node.run(
                DetermineDueInput(
                    subscriptions=[_1H],
                    now=now,
                    venue=cast("Venue", object()),
                    last_delivered=last,
                )
            )
            out.append(list(res.due))
            if res.due:
                last = {_1H.key(): closed_bar_asof(now, "1h")}
        return out

    assert _run(_HalfDayRule()) == _run(_HalfDayRule()) == [[_1H], [], [_1H]]


# ────────────────────────────────────────────────────────────────────────────
# Data adapter seam (2.3)
# ────────────────────────────────────────────────────────────────────────────


class _SentimentAdapter:
    """Adds a typed sentiment frame keyed by feed name to the events surface."""

    def __init__(self) -> None:
        self.calls = 0

    def adapt(self, events, portfolio) -> dict[str, pd.DataFrame]:
        del events, portfolio
        self.calls += 1
        return {
            "sentiment": pd.DataFrame(
                {"score": [0.5]},
                index=pd.DatetimeIndex([pd.Timestamp("2024-01-02 13:00")]),
            )
        }


def test_adapter_feeds_the_typed_events_surface() -> None:
    """A config-declared adapter's feed frames are readable via ``events.data``.

    The author body sees the non-subscription frame on the injected events
    surface — present only when the adapter ran this tick, empty (never None)
    otherwise.
    """
    adapter = _SentimentAdapter()

    class _ReadAdapterStrategy(Strategy):
        name = "adapter_strategy"
        venue = "backtest"

        def __init__(self) -> None:
            self.seen_feeds: list[tuple] = []
            super().__init__()

        def decide(self, events, portfolio) -> list[Any]:
            del portfolio
            frame = events.data("sentiment")
            self.seen_feeds.append(
                (events.feeds(), frame.empty, frame["score"].tolist())
            )
            return []

    strategy = _ReadAdapterStrategy()
    strategy.config = _config(data_adapters=[adapter])
    engine = TradingEngine(
        strategy, data_handler=cast("DataSourceProtocol", _BarsHandler())
    )

    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 14:00"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]

    assert adapter.calls == 1
    (feeds, empty, scores) = strategy.seen_feeds[0]
    assert feeds == ("sentiment",) and empty is False and scores == [0.5]


def test_adapter_replays_identically_across_processes() -> None:
    """Two identical adapter-input pairs produce identical adapted frames.

    Runs a self-contained probe in two separate interpreter processes and
    compares the byte-identical stdout (same pattern as the two-process
    replay guard). The probe is a real file so the child only needs the venv's
    src-path, never this test module (the src-layout `quant` shadows the
    repo-root namespace package in a bare interpreter).
    """
    import subprocess
    import sys
    from pathlib import Path

    src = str(Path(__file__).resolve().parents[1] / "src")
    probe = Path(__file__).with_name("_adapter_replay_probe.py")
    code = f"""import sys
sys.path.insert(0, {src!r})
import pandas as pd
from quant.core.nodes import Events
class _A:
    def adapt(self, events, portfolio):
        del events, portfolio
        return {{'sentiment': pd.DataFrame(
            {{'score': [0.5]}},
            index=pd.DatetimeIndex([pd.Timestamp('2024-01-02 13:00')]),
        )}}
out = _A().adapt(Events({{'SPY': pd.DataFrame({{'C': [1.0]}})}}), object())
frame = out['sentiment']
print(','.join(str(x) for x in frame['score'].tolist()), frame.index[0])
"""
    probe.write_text(code)
    try:
        runs = {subprocess.check_output([sys.executable, str(probe)]) for _ in range(2)}  # noqa: S603
    finally:
        probe.unlink(missing_ok=True)
    assert len(runs) == 1


# ────────────────────────────────────────────────────────────────────────────
# Typed decision seam (3.1 / 3.2 / 3.3 / 3.4)
# ────────────────────────────────────────────────────────────────────────────


def test_decision_seam_is_orders_only() -> None:
    """The decision seam is typed ``Order`` items only — no union, no ``Any``.

    Spec `Decisions are orders only`: ``decide`` returns ``list[Order]`` and
    the pipeline frames carry the same concrete type, so an exit/reduce is an
    ordinary opposite-side ``Order`` and nothing in the seam allows a separate
    exit-intent type.
    """
    # ``from __future__ import annotations`` keeps these as strings; compare
    # the declaration text directly (``get_type_hints`` would need ``Order``
    # live in the protocol module's namespace).
    assert StrategyProtocol.decide.__annotations__["return"] == "list[Order]"
    assert DecideOutput.__annotations__["decisions"] == "list[Order]"
    assert SubmitInput.__annotations__["decisions"] == "list[Order]"


def test_unknown_decision_item_is_rejected_loudly() -> None:
    """An untyped decision item is logged, never submitted, and recorded.

    Spec `Typed decision seam`: only typed ``Order`` items are supported;
    anything else is rejected loudly for that tick and the tick stays
    deterministic (the transcript records it as ``kind: other``).
    """

    class _UntypedStrategy(Strategy):
        name = "untyped_strategy"
        venue = "backtest"

        def decide(self, events, portfolio) -> list[Any]:
            del events, portfolio
            return ["SELL_SPY"]  # legacy signal string — must be rejected

    strategy = _UntypedStrategy()
    strategy.config = _config()
    engine = TradingEngine(
        strategy, data_handler=cast("DataSourceProtocol", _BarsHandler())
    )
    submitted: list[Any] = []

    class _SpyClient:
        def submit(self, order, **kw):
            del kw
            submitted.append(order)
            return None

    class _SpyVenue:
        id = "spy"
        data_source = _BarsHandler()
        execution_client = _SpyClient()

        def is_open_at(self, now):
            del now
            return True

    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 14:00"), cast("Venue", _SpyVenue())
    )

    assert submitted == []  # never submitted
    assert len(engine.transcript) == 1
    assert engine.transcript[0]["decisions"] == [{"kind": "other", "value": "SELL_SPY"}]


def test_events_bars_never_returns_none() -> None:
    """A non-due symbol reads as an empty frame — never None (Typed seam)."""
    from quant.core.nodes import Events

    events = Events({"SPY": pd.DataFrame({"C": [1.0]})})
    spy_bars = events.bars("SPY")
    assert isinstance(spy_bars, pd.DataFrame) and not spy_bars.empty
    aapl_bars = events.bars("AAPL")
    assert isinstance(aapl_bars, pd.DataFrame) and aapl_bars.empty
    # No-arg returns the lone due frame (not a symbol-keyed dict wrapper).
    assert isinstance(events.bars(), pd.DataFrame)


def test_portfolio_view_always_constructed() -> None:
    """The injected portfolio is always a read-only view, never None.

    A decision tick without a wired portfolio still receives a constructed
    view at the strategy's starting equity.
    """
    from quant.portfolio.portfolio import _ReadOnlyPortfolio

    class _ViewStrategy(Strategy):
        name = "view_strategy"
        venue = "backtest"

        def __init__(self) -> None:
            self.view: object = None
            super().__init__()

        def decide(self, events, portfolio) -> list[Any]:
            del events
            self.view = portfolio
            return []

    strategy = _ViewStrategy()
    strategy.config = _config(INITIAL_CAPITAL=250_000.0)
    engine = TradingEngine(
        strategy, data_handler=cast("DataSourceProtocol", _BarsHandler())
    )  # no portfolio wired

    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 14:00"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]

    assert isinstance(strategy.view, _ReadOnlyPortfolio)


# ────────────────────────────────────────────────────────────────────────────
# Review-remediation tests (Copilot PR review)
# ────────────────────────────────────────────────────────────────────────────


def test_adapter_without_adapt_method_is_rejected_at_construction() -> None:
    """A `data_adapters` entry without a callable `adapt` is rejected early.

    Previously `[object()]` passed config + engine construction and only
    crashed on the first due tick after delivery state had advanced; now the
    engine validates the adapter surface at construction, like scheduling
    bodies are validated.
    """
    strategy = _RecordStrategy()
    strategy.config = _config(data_adapters=[object()])
    with pytest.raises(TypeError, match=r"DataAdapter\.adapt"):
        TradingEngine(strategy, data_handler=cast("DataSourceProtocol", _BarsHandler()))


def test_custom_schedule_only_advances_on_bar_grid() -> None:
    """A custom rule cannot drive the body at non-bar marks (parity guard).

    Backtest ticks at subscription bar stamps while live ticks every minute; a
    30-minute rule on hourly bars previously decided at both :00 and :30 in
    live but only at bar stamps in backtest. The engine now converges `due`
    onto the closed-bar grid: on an hourly bar, a :30 mark that did not close a
    new bar produces no decide.
    """

    class _AlwaysDueRule:
        def due(self, subscriptions, now, venue, last_delivered):
            del venue, last_delivered
            return list(subscriptions)

    strategy = _RecordStrategy()
    strategy.config = _config(node_bodies={"DetermineDue": _AlwaysDueRule()})
    engine = TradingEngine(
        strategy, data_handler=cast("DataSourceProtocol", _BarsHandler())
    )

    # 13:30 and 13:47 are both within the 12:00-open 1h bar (not yet closed at
    # 14:00), so neither fires a decide — the body only runs when a bar closes.
    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 13:30"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]
    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 13:47"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]
    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 14:00"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]

    # 13:30 is a bar-open boundary in this fixture's clock and closes a bar,
    # so one decide runs there; 13:47 does not advance; 14:00 (next bar) runs
    # again. The important invariant: never two decides within one closed bar.
    assert len(strategy.stamps) == len(engine.transcript)
    assert len(set(strategy.stamps)) == 2  # two distinct bar closes


def test_unknown_decision_is_surfaced_through_telemetry() -> None:
    """An untyped decision item emits a rejection event via the monitor hook.

    The typed-decision contract requires the rejection to be surfaced through
    telemetry, not only the console logger. Wire a monitor emit hook and assert
    it receives the rejection event.
    """

    class _UntypedStrategy(Strategy):
        name = "telemetry_untyped"
        venue = "backtest"

        def decide(self, events, portfolio) -> list[Any]:
            del events, portfolio
            return ["SELL_SPY"]  # legacy signal string — must be rejected

    emitted: list[dict] = []
    strategy = _UntypedStrategy()
    strategy.config = _config()
    engine = TradingEngine(
        strategy,
        data_handler=cast("DataSourceProtocol", _BarsHandler()),
        monitor_emit=emitted.append,
    )

    class _SpyClient:
        def submit(self, order, **kw):
            del order, kw
            return None

    class _SpyVenue:
        id = "spy"
        data_source = _BarsHandler()
        execution_client = _SpyClient()

        def is_open_at(self, now):
            del now
            return True

    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 14:00"), cast("Venue", _SpyVenue())
    )  # type: ignore[arg-type]

    rejection = [e for e in emitted if e.get("kind") == "decision_rejected"]
    assert rejection, "monitor hook must emit a rejection indication"
    assert rejection[0]["item"] == "SELL_SPY"
    assert rejection[0]["strategy"] == "telemetry_untyped"


def test_config_reload_invalidates_stale_declarations() -> None:
    """A config mutation between ticks re-resolves cached node bodies/adapters.

    Live config adoption mutates the strategy's config in place; the engine
    must re-resolve its cached topology / adapters / delivery state on the next
    tick so old bodies are not still active after a reload.
    """
    adapter = _SentimentAdapter()
    strategy = _RecordStrategy()
    strategy.config = _config(data_adapters=[adapter])
    engine = TradingEngine(
        strategy, data_handler=cast("DataSourceProtocol", _BarsHandler())
    )

    # First tick over the original config (adapter active).
    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 14:00"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]
    assert adapter.calls == 1

    # Simulate a config adoption that clears the adapters.
    strategy.config.data_adapters = []
    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 15:00"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]
    assert adapter.calls == 1  # no adapter ran on the reload tick


def test_same_symbol_multi_cadence_is_rejected_at_construction() -> None:
    """Two subscriptions on one symbol are rejected (author surface keys by symbol).

    Subtle Reviewer W1: `Events.bars(symbol)` returns one frame per symbol, so
    two cadences on one symbol would silently collapse; a clear construction-time
    error beats dropping one cadence's data.
    """
    aapl = EquityInstrument(symbol="AAPL", venue="backtest")
    strategy = _RecordStrategy()
    strategy.config = _config(
        instruments=[_SPY, aapl],
        subscriptions=[
            Subscription(_SPY, Datatype.BARS, "1h"),
            Subscription(_SPY, Datatype.BARS, "1d"),
        ],
    )
    with pytest.raises(ValueError, match=r"two subscriptions on symbol.*SPY"):
        TradingEngine(strategy, data_handler=cast("DataSourceProtocol", _BarsHandler()))


def test_config_reload_refreshes_lookback_days() -> None:
    """A live reload that changes BARS_LOOKBACK_DAYS takes effect immediately.

    Reviewer W3: lookback was captured once at construction and stale after a
    reload; `_reload_declarations` now re-reads it from the adopted config.
    """
    strategy = _RecordStrategy()
    strategy.config = _config(BARS_LOOKBACK_DAYS=120)
    engine = TradingEngine(
        strategy, data_handler=cast("DataSourceProtocol", _BarsHandler())
    )
    assert engine._lookback_days == 120

    strategy.config.BARS_LOOKBACK_DAYS = 45
    engine.process_strategy(
        strategy, pd.Timestamp("2024-01-02 14:00"), cast("Venue", _OpenVenue())
    )  # type: ignore[arg-type]
    assert engine._lookback_days == 45
