"""Declarative strategy surface.

Verifies the strategy base contract: a strategy carries a config of its own
(at minimum the declared instruments + venue the run routes on), implements
``fetch`` (an async generator yielding ``Delivered`` frames) and the single
author body ``decide(data, portfolio)``, and is validated at construction —
the 3-method contracted (calculate_indicators/generate_signals/manage_trade)
surface is absent here.
"""

from __future__ import annotations

import asyncio
import logging
from typing import ClassVar, cast

import pandas as pd
import pytest

from quant.core import Delivered, StrategyBase
from quant.instruments import EquityInstrument
from quant.portfolio import Portfolio
from quant.venue.base import Venue
from tests._configs import FakeStrategyConfig, fake_venue

_SPY = EquityInstrument(symbol="SPY", venue="backtest")


def _config(**overrides) -> FakeStrategyConfig:
    """A config for the test strategies below (this test's own declaration)."""
    kwargs: dict = {
        "MAX_HOLDING_MINUTES": 60,
        "BASE_SLIPPAGE_FACTOR": 0.0,
        "instruments": [_SPY],
        "venue": "backtest",
    }
    kwargs.update(overrides)
    return FakeStrategyConfig(**kwargs)


class MaCross(StrategyBase):
    name: ClassVar[str] = "ma_cross"
    venue: ClassVar[str] = "backtest"

    def __init__(self) -> None:
        self.config = _config()
        self.instruments = list(self.config.instruments)
        super().__init__(venue=self.config.venue)

    async def fetch(self, venue, *, stop=None, run_start=None):
        """One empty frame per call — no data reads in these tests."""
        yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 15:00"), "1h")

    def decide(self, data: object, portfolio: object) -> list:
        # generate entries from data AND evaluate portfolio positions: one body.
        return []


class ExitAware(StrategyBase):
    name: ClassVar[str] = "exit_aware"
    venue: ClassVar[str] = "backtest"

    def __init__(self) -> None:
        self.config = _config()
        self.instruments = list(self.config.instruments)
        super().__init__(venue=self.config.venue)

    async def fetch(self, venue, *, stop=None, run_start=None):
        yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 15:00"), "1h")

    def decide(self, data: object, portfolio: object) -> list:
        # reads the injected portfolio's open positions to decide exits
        return [p for p in cast("list", portfolio) if getattr(p, "should_exit", False)]


def test_declarative_strategy_constructs_and_resolves() -> None:
    s = MaCross()
    assert s.name == "ma_cross"
    assert s.venue == "backtest"
    assert s.instruments == [_SPY]
    assert callable(s.decide)
    assert s.decide(pd.DataFrame(), None) == []


def test_decide_is_single_decision_body() -> None:
    calls: list = []

    class Rec(StrategyBase):
        def __init__(self) -> None:
            self.config = _config()
            self.instruments = list(self.config.instruments)
            super().__init__(venue=self.config.venue)

        async def fetch(self, venue, *, stop=None, run_start=None):
            yield Delivered(object(), pd.Timestamp("2024-01-02 15:00"), "1h")

        def decide(self, data: object, portfolio: object) -> list:
            calls.append(data)
            return []

    rec = Rec()
    assert rec.decide(["bar"], object()) == []
    # the author body received exactly the data it was handed
    assert calls == [["bar"]]


def test_fetch_yields_frames_driven_by_run() -> None:
    """The run consumes exactly the frames ``fetch`` yields, in order."""
    stamps = [
        pd.Timestamp("2024-01-02 13:00"),
        pd.Timestamp("2024-01-02 14:00"),
    ]
    seen: list = []

    class Capture(StrategyBase):
        def __init__(self) -> None:
            self.config = _config()
            self.instruments = list(self.config.instruments)
            super().__init__(venue=self.config.venue)

        async def fetch(self, venue, *, stop=None, run_start=None):
            for ts in stamps:
                yield Delivered(pd.DataFrame(), ts, "1h")

        def decide(self, data: object, portfolio: object) -> list:
            seen.append(data)
            return []

    records = asyncio.run(Capture().run(cast("Venue", fake_venue())))
    assert len(records) == 2
    assert [r["now"] for r in records] == [s.isoformat() for s in stamps]


def test_registered_venue_accepted_at_construction() -> None:
    # a strategy declaring a registered venue id constructs with resolvable
    # declarations; the declared id is also stamped on the instance.
    for venue_id in ("backtest", "alpaca"):

        class V(StrategyBase):
            venue = venue_id

            def __init__(self) -> None:
                self.config = _config(venue=venue_id)
                self.instruments = list(self.config.instruments)
                super().__init__(venue=self.config.venue)

            async def fetch(self, venue, *, stop=None, run_start=None):
                yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 15:00"), "1h")

            def decide(self, data: object, portfolio: object) -> list:
                return []

        v = V()
        assert v.venue == venue_id


def test_unknown_venue_rejected_at_construction() -> None:
    # a strategy declaring a venue id that is not registered fails at
    # construction with a clear message naming the id + the registered set.
    class BadVenue(StrategyBase):
        venue = "not_a_registered_venue"

        def __init__(self) -> None:
            self.config = _config(venue="not_a_registered_venue")
            super().__init__(venue=self.config.venue)

        async def fetch(self, venue, *, stop=None, run_start=None):
            yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 15:00"), "1h")

        def decide(self, data: object, portfolio: object) -> list:
            return []

    with pytest.raises(ValueError) as exc:
        BadVenue()
    assert "not_a_registered_venue" in str(exc.value)
    assert "backtest" in str(exc.value)


def test_unknown_venue_via_config_rejected_at_construction() -> None:
    # the venue may live on ``config`` rather than the class; still rejected at
    # construction if unregistered.
    class ConfigVenue(StrategyBase):
        def __init__(self) -> None:
            self.config = _config(venue="bogus_venue")
            super().__init__(venue=self.config.venue)

        async def fetch(self, venue, *, stop=None, run_start=None):
            yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 15:00"), "1h")

        def decide(self, data: object, portfolio: object) -> list:
            return []

    with pytest.raises(ValueError):
        ConfigVenue()


def test_any_config_object_is_stored_as_given() -> None:
    """The base never inspects the config: a strategy's config is its own."""

    class OwnConfig(StrategyBase):
        venue = "backtest"

        def __init__(self) -> None:
            self.config = "not-a-config"
            super().__init__()

        async def fetch(self, venue, *, stop=None, run_start=None):
            yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 15:00"), "1h")

        def decide(self, data: object, portfolio: object) -> list:
            return []

    assert OwnConfig().config == "not-a-config"


def test_missing_fetch_rejected_at_construction() -> None:
    """A strategy without ``fetch`` is rejected, naming the missing method."""

    class NoFetch(StrategyBase):
        def __init__(self) -> None:
            self.config = _config()
            self.instruments = list(self.config.instruments)
            super().__init__(venue=self.config.venue)

        def decide(self, data: object, portfolio: object) -> list:
            return []

    with pytest.raises(TypeError) as exc:
        NoFetch()
    assert "fetch" in str(exc.value)


def test_missing_decide_rejected_at_construction() -> None:
    """A strategy without ``decide`` is rejected, naming the missing method."""

    class NoDecide(StrategyBase):
        def __init__(self) -> None:
            self.config = _config()
            self.instruments = list(self.config.instruments)
            super().__init__(venue=self.config.venue)

        async def fetch(self, venue, *, stop=None, run_start=None):
            yield Delivered(pd.DataFrame(), pd.Timestamp("2024-01-02 15:00"), "1h")

    with pytest.raises(TypeError) as exc:
        NoDecide()
    assert "decide" in str(exc.value)


def test_decide_evaluates_portfolio_for_exits() -> None:
    held = [
        type("Pos", (), {"should_exit": True})(),
        type("Pos", (), {"should_exit": False})(),
    ]
    out = ExitAware().decide([], held)
    assert len(out) == 1 and out[0].should_exit is True


def test_dispatch_streams_decision_record_to_monitor() -> None:
    """One decision record is streamed to the emit hook the instant it is made.

    The emitted event carries the deterministic record verbatim plus a
    wall-clock observed-at stamp and the strategy tag; the in-memory record
    itself keeps no wall clock, so goldens/replays see nothing ambient.
    """
    events: list[dict] = []

    class Deciding(StrategyBase):
        def __init__(self) -> None:
            self.config = _config()
            super().__init__(venue=self.config.venue, monitor_emit=events.append)

        async def fetch(self, venue, *, stop=None, run_start=None):
            yield Delivered(object(), pd.Timestamp("2024-01-02 15:00"), "1h")

        def decide(self, data: object, portfolio: object) -> list:
            return []

    s = Deciding()
    records = asyncio.run(s.run(cast("Venue", fake_venue())))
    assert len(records) == 1
    # the emit hook also carries the per-frame DECIDE timing span, same hook:
    # keep only the structured decision rows this test is about
    decision_events = [e for e in events if e.get("kind") == "decision"]
    assert len(decision_events) == 1
    event = decision_events[0]
    assert event["kind"] == "decision"
    assert event["strategy"] == s._log.name
    assert event["now"] == records[0]["now"]
    assert event["decisions"] == records[0]["decisions"]
    assert event["fills"] == records[0]["fills"]
    assert "ts" in event
    assert "ts" not in records[0]


def test_dispatch_streams_fill_and_submit_telemetry() -> None:
    """A reported fill streams a fill log row and a submit-latency span event.

    Both ride the same emit hook the decision record uses (``decision`` must
    also land); the per-frame loop is unchanged — the fill row only fires when
    a fill actually occurs, so it adds nothing to frames with no fills.
    """
    from types import SimpleNamespace

    from quant.order import make_order
    from quant.portfolio import Fill, Side

    events: list[dict] = []

    class Filling(StrategyBase):
        def __init__(self) -> None:
            self.config = _config()
            self.instruments = list(self.config.instruments)
            super().__init__(venue=self.config.venue, monitor_emit=events.append)

        async def fetch(self, venue, *, stop=None, run_start=None):
            yield Delivered(object(), pd.Timestamp("2024-01-02 15:00"), "1d")

        def decide(self, data: object, portfolio: object) -> list:
            return [make_order(self.instruments[0], "BUY", 2.5, strategy=self.name)]

    class FillVenue:
        """A venue whose execution client reports a fill for every order."""

        portfolio = Portfolio(starting_equity=10_000.0)
        execution_client = SimpleNamespace(
            submit=lambda order, **kw: Fill(
                venue="backtest",
                symbol="SPY",
                side=Side.BUY,
                qty=2.5,
                price=101.0,
                strategy="filling",
            )
        )

    s = Filling()
    records = asyncio.run(s.run(cast("Venue", FillVenue())))
    assert len(records) == 1
    kinds = [e["kind"] for e in events]
    assert "decision" in kinds
    assert "fill" in kinds
    assert "decision_submit" in kinds  # submit-latency span event
    fill_event = next(e for e in events if e["kind"] == "fill")
    assert fill_event["side"] == "buy"
    assert fill_event["strategy"] == s._log.name


def test_skipped_frame_emits_no_decision_record() -> None:
    """A session-gated (skipped) frame leaves no decision record and no emit."""

    class ClosedVenue:
        """A venue whose session rejects every frame."""

        def is_open_at(self, now: object) -> bool:
            return False

    events: list[dict] = []

    class Gated(StrategyBase):
        def __init__(self) -> None:
            self.config = _config()
            super().__init__(venue=self.config.venue, monitor_emit=events.append)

        async def fetch(self, venue, *, stop=None, run_start=None):
            yield Delivered(object(), pd.Timestamp("2024-01-02 15:00"), "1h")

        def decide(self, data: object, portfolio: object) -> list:
            raise AssertionError("decide must not run for a closed session")

    gated = Gated()
    records = asyncio.run(gated.run(cast("Venue", ClosedVenue())))
    assert records == []
    assert events == []


def test_raising_submit_is_contained_and_frame_still_recorded() -> None:
    """A venue submission that raises must not abort the run.

    A live execution client raises on ordinary broker conditions, so the
    failure is fenced per order: the frame is still recorded, a passing order
    in the same frame keeps its fill, and later frames still dispatch.
    """
    from types import SimpleNamespace

    from quant.order import make_order
    from quant.portfolio import Fill, Side

    class FlakyVenue:
        """First submit fills, second raises, third fills."""

        portfolio = Portfolio(starting_equity=10_000.0)
        execution_client = SimpleNamespace(submit=lambda order, **kw: _flaky(order))

    calls = {"n": 0}

    def _flaky(order):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("broker rejected the order")
        return Fill(
            venue="backtest",
            symbol="SPY",
            side=Side.BUY,
            qty=1.0,
            price=100.0,
            strategy="flaky",
        )

    stamps = [pd.Timestamp("2024-01-02 15:00"), pd.Timestamp("2024-01-02 16:00")]

    class TwoOrders(StrategyBase):
        name = "two_orders"
        venue = "backtest"

        def __init__(self) -> None:
            self.config = _config()
            self.instruments = list(self.config.instruments)
            super().__init__(venue=self.config.venue)

        async def fetch(self, venue, *, stop=None, run_start=None):
            for ts in stamps:
                yield Delivered(object(), ts, "1d")

        def decide(self, data, portfolio) -> list:
            return [make_order(self.instruments[0], "BUY", 1.0, strategy=self.name)]

    venue = cast("Venue", FlakyVenue())
    records = asyncio.run(TwoOrders().run(venue))
    # Both frames recorded despite the middle submission raising.
    assert len(records) == 2
    assert len(records[0]["decisions"]) == len(records[0]["fills"]) == 1
    assert records[1]["fills"] == [None]  # the raising submit records no fill


def test_fetch_generator_is_closed_when_the_run_ends() -> None:
    """``run`` closes the fetch generator, so an author's ``finally`` cleanup
    runs at run end instead of at event-loop shutdown."""
    closed: list[bool] = []

    class Cleanup(StrategyBase):
        name = "cleanup"
        venue = "backtest"

        def __init__(self) -> None:
            self.config = _config()
            self.instruments = list(self.config.instruments)
            super().__init__(venue=self.config.venue)

        async def fetch(self, venue, *, stop=None, run_start=None):
            try:
                yield Delivered(object(), pd.Timestamp("2024-01-02 15:00"), "1d")
            finally:
                closed.append(True)

        def decide(self, data, portfolio) -> list:
            return []

    asyncio.run(Cleanup().run(cast("Venue", fake_venue())))
    assert closed == [True]


def test_account_read_failure_prefers_last_known_portfolio() -> None:
    """A failing venue account read must not look like an empty account.

    It logs loudly and falls back to the venue's last known portfolio, so an
    author body cannot mistake a transient broker error for holding nothing.
    """
    from quant.portfolio import Portfolio

    held = Portfolio(starting_equity=50_000.0)

    class BrokerDown:
        id = "alpaca"
        portfolio = held

        def reconstruct_portfolio(self, now=None):
            raise RuntimeError("broker API unavailable")

    seen: list = []

    class Reader(StrategyBase):
        name = "reader"
        venue = "backtest"

        def __init__(self) -> None:
            self.config = _config()
            self.instruments = list(self.config.instruments)
            super().__init__(venue=self.config.venue)

        async def fetch(self, venue, *, stop=None, run_start=None):
            yield Delivered(object(), pd.Timestamp("2024-01-02 15:00"), "1d")

        def decide(self, data, portfolio) -> list:
            seen.append(portfolio)
            return []

    details: list[str] = []

    class _Capture(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            if record.exc_info:
                details.append(record.getMessage())

    log = logging.getLogger("quant.core.strategy.reader")
    handler = _Capture()
    log.addHandler(handler)
    try:
        asyncio.run(Reader().run(cast("Venue", BrokerDown())))
    finally:
        log.removeHandler(handler)

    assert seen and details, "the failure must be logged, not swallowed"
    # The last known account is used, not a synthetic empty one.
    assert seen[0].starting_equity == 50_000.0
