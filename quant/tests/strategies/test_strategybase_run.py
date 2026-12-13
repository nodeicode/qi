"""StrategyBase.run pipeline (spec `decision-engine` One deterministic entry).

Drives a minimal fetch/decide strategy through the strategy-owned run path
with scripted frame feeds and asserts the three pipeline contracts: frame
order is preserved, the venue session gates intraday frames (while
daily-or-longer bars pass a closed session), and every returned ``Order`` is
submitted to the venue's execution client; plus the pub/sub seam where one
due ``fetch`` publishing two frames produces two ``decide`` calls and two
decision-record entries.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from types import SimpleNamespace

import pandas as pd
import pytest

from quant.core import Delivered, StrategyBase
from quant.data import Feed
from quant.order import Order, make_order
from quant.portfolio import Side
from quant.strategies.example_equity.strategy import ExampleEquityConfig
from quant.venue import BacktestVenue
from quant.venue.base import Venue

_SPY = "SPY"
_INTRADAY = Feed(symbol=_SPY, venue="backtest", cadence="15m")
_DAILY = Feed(symbol=_SPY, venue="backtest", cadence="1d")

# The backtest venue's default session is 13:30-20:00 UTC; 12:00 UTC is a
# closed-market instant and 15:00 UTC an open-market instant.
_CLOSED_NOW = pd.Timestamp("2024-01-02 12:00")
_OPEN_NOW = pd.Timestamp("2024-01-02 15:00")


@dataclass
class _RecorderClient:
    """Stands in for a venue execution client: records every submitted order."""

    submitted: list = None  # type: ignore[assignment]

    def __post_init__(self) -> None:
        self.submitted = list(self.submitted or [])

    def submit(self, order: object, *, now=None, cadence=None):
        del now, cadence  # the recorder captures orders, not clock metadata
        self.submitted.append(order)
        return None


def _venue() -> tuple[BacktestVenue, _RecorderClient]:
    """A plain backtest venue (open 13:30-20:00 UTC) + a recording client."""
    client = _RecorderClient()
    venue = BacktestVenue(execution_client=client)
    return venue, client


def _config(venue: str = "backtest") -> ExampleEquityConfig:
    return ExampleEquityConfig(venue=venue)


def _frame(open_: float, close: float) -> pd.DataFrame:
    idx = pd.DatetimeIndex(["2024-01-02 14:30", "2024-01-02 14:45"]).as_unit("us")
    return pd.DataFrame(
        {
            "Open": [open_] * 2,
            "High": [max(open_, close)] * 2,
            "Low": [min(open_, close)] * 2,
            "Close": [close] * 2,
            "Volume": [1000.0] * 2,
        },
        index=idx,
    )


class _Minimal(StrategyBase):
    """Records every dispatched frame; returns one market BUY order per body run."""

    name = "minimal"

    def __init__(self, config=None) -> None:
        self.seen: list = []
        super().__init__(config)

    def fetch(self, now: object, venue: Venue) -> None:
        # No-op: tests publish frames directly through the queue seam.
        return None

    def decide(self, data: object, portfolio: object) -> list[Order]:
        self.seen.append(data)
        return [
            make_order(
                self.config.instruments[0],
                Side.BUY,
                2,
                strategy=self.name,
            )
        ]


def _minimal() -> _Minimal:
    return _Minimal(_config())


def _monitored() -> tuple[_Minimal, list]:
    """A minimal strategy whose emit hook is stamped post-construction (the
    live trader stamps loaded strategies the same way); returns the strategy
    and the list every emitted telemetry event lands in."""
    events: list = []
    strategy = _Minimal(_config())
    strategy._monitor_emit = events.append
    return strategy, events


def _assert_emit_to_process(obs: dict) -> None:
    """One aggregate latency observation with monotonic percentiles (ms)."""
    assert obs.get("kind") == "emit_to_process"
    assert obs["min_ms"] <= obs["p50_ms"] <= obs["p95_ms"] <= obs["max_ms"]


class TestFetchErrorContainment:
    """A per-stamp fetch exception is contained: the run completes, later
    stamps still process, and telemetry records a ``fetch_error`` span."""

    def test_raising_fetch_is_contained_and_later_stamps_processed(self) -> None:
        class _FlakyFetch(StrategyBase):
            name = "flaky_fetch"

            def __init__(self, config=None) -> None:
                self.fetches = 0
                self.decides = 0
                super().__init__(config)

            def fetch(self, now: object, venue: Venue) -> None:
                self.fetches += 1
                if self.fetches == 1:
                    raise RuntimeError("data source down")
                # A healthy fetch publishes one frame for its declared feed.
                self.publish(
                    _DAILY,
                    _frame(float(self.fetches), float(self.fetches) + 1.0),
                    now=now,
                )

            def decide(self, data: object, portfolio: object) -> list[Order]:
                self.decides += 1
                return []

        events: list = []
        strategy = _FlakyFetch(_config())
        strategy._monitor_emit = events.append
        venue, _client = _venue()

        # Two due stamps: the first fetch fails hard, the second recovers and
        # publishes a frame the pipeline then dispatches.
        asyncio.run(
            strategy.run(
                venue,
                source=[_OPEN_NOW, _OPEN_NOW + pd.Timedelta("1h")],
            )
        )

        assert strategy.fetches == 2, "the loop must survive the first failure"
        assert strategy.decides == 1, "the recovered stamp must still dispatch"
        assert len(strategy.records) == 1
        kinds = [e.get("kind") for e in events]
        assert "fetch_error" in kinds, "the failed fetch must emit a fetch_error span"
        assert kinds.count("fetch") == 1, "only the healthy fetch reports kind fetch"

    def test_no_hook_fetch_failure_still_contained(self) -> None:
        """Without a monitor hook a raising fetch is still logged and skipped;
        the run returns and later stamps process."""

        class _RaisingFetch(StrategyBase):
            name = "raising_fetch"

            def __init__(self, config=None) -> None:
                self.fetches = 0
                super().__init__(config)

            def fetch(self, now: object, venue: Venue) -> None:
                self.fetches += 1
                raise RuntimeError("always down")

            def decide(self, data: object, portfolio: object) -> list[Order]:
                return []

        strategy = _RaisingFetch(_config())  # no monitor hook wired
        venue, _client = _venue()
        records = asyncio.run(
            strategy.run(
                venue,
                source=[_OPEN_NOW, _OPEN_NOW + pd.Timedelta("1h")],
            )
        )
        assert strategy.fetches == 2
        assert records == []


class TestWarmPathSeedsMemBars:
    """The warm ``backfill`` read also seeds the venue's live in-memory bar
    store best-effort, so the store's fast path starts warm."""

    def test_backfill_seeds_mem_bars_with_frame_and_seed_end(self) -> None:
        frame = _frame(100.0, 102.0)
        calls: list = []

        class _RecordingSource:
            def get_data(self, feed, start, end, *, use_cache=True, adjustment=None):
                return frame

            def seed_mem_bars(
                self, feed, seeded, seed_end=None, *, adjustment="all"
            ) -> None:
                calls.append((feed, seeded, seed_end))

        venue = SimpleNamespace(data_source=_RecordingSource())
        strategy = _minimal()

        assert strategy.backfill(venue, now=_OPEN_NOW) is True
        assert len(calls) == 1
        feed, seeded, seed_end = calls[0]
        assert feed is strategy.feeds[0]
        assert seeded.equals(frame)
        # The REST frame is authoritative through the last closed bar's close
        # (1h bars: the 14:00 bar closes at 15:00 UTC).
        assert seed_end == pd.Timestamp("2024-01-02 15:00", tz="UTC")

    def test_raising_seed_is_swallowed_best_effort(self) -> None:
        """A failing ``seed_mem_bars`` must not abort the warm path: the read
        already succeeded, so the feed still counts as warmed."""

        class _SeedFailSource:
            def get_data(self, feed, start, end, *, use_cache=True, adjustment=None):
                return _frame(100.0, 102.0)

            def seed_mem_bars(
                self, feed, seeded, seed_end=None, *, adjustment="all"
            ) -> None:
                raise RuntimeError("store unavailable")

        venue = SimpleNamespace(data_source=_SeedFailSource())
        strategy = _minimal()
        assert strategy.backfill(venue, now=_OPEN_NOW) is True

    def test_empty_frame_skips_seed(self) -> None:
        calls: list = []

        class _EmptySource:
            def get_data(self, feed, start, end, *, use_cache=True, adjustment=None):
                return pd.DataFrame()

            def seed_mem_bars(
                self, feed, seeded, seed_end=None, *, adjustment="all"
            ) -> None:
                calls.append((feed, seeded, seed_end))

        venue = SimpleNamespace(data_source=_EmptySource())
        strategy = _minimal()
        assert strategy.backfill(venue, now=_OPEN_NOW) is True
        assert calls == [], "an empty warm read has nothing to seed"


class TestRunPipeline:
    def test_scripted_frame_feed_preserves_order_and_submits_orders(self) -> None:
        strategy = _minimal()
        venue, client = _venue()

        f1 = _frame(100.0, 102.0)
        f2 = _frame(102.0, 104.0)
        records = strategy.run_sync(
            venue,
            [
                Delivered(_INTRADAY, f1, _OPEN_NOW),
                Delivered(_INTRADAY, f2, _OPEN_NOW),
            ],
        )

        # Frame order is exactly the published order; one record per frame.
        assert len(strategy.seen) == 2
        assert strategy.seen[0].equals(f1)
        assert strategy.seen[1].equals(f2)
        assert len(records) == 2
        # One decide per frame → every returned order reached the venue as-is.
        assert len(client.submitted) == 2
        assert all(o.quantity == 2 for o in client.submitted)
        assert all(o.side is Side.BUY for o in client.submitted)

    def test_closed_session_gates_intraday_but_not_daily(self) -> None:
        strategy = _minimal()
        venue, client = _venue()

        intraday = Delivered(_INTRADAY, _frame(100.0, 102.0), _CLOSED_NOW)
        daily = Delivered(_DAILY, _frame(100.0, 102.0), _CLOSED_NOW)

        records = strategy.run_sync(venue, [intraday, daily])

        # The intraday frame ran no body at a closed market (no decide, no
        # order, no record); the daily bar represents its whole session and
        # dispatched normally.
        assert len(strategy.seen) == 1 and strategy.seen[0].equals(daily.data)
        assert len(records) == 1
        assert records[0]["feed"] == list(_DAILY.key())
        assert len(client.submitted) == 1

    def test_open_session_dispatches_intraday(self) -> None:
        strategy = _minimal()
        venue, client = _venue()
        records = strategy.run_sync(
            venue, [Delivered(_INTRADAY, _frame(1.0, 2.0), _OPEN_NOW)]
        )
        assert len(records) == 1
        assert len(strategy.seen) == 1
        assert len(client.submitted) == 1

    def test_execution_client_absent_reports_no_fill(self) -> None:
        strategy = _minimal()
        venue = BacktestVenue()  # no execution client wired
        records = strategy.run_sync(
            venue, [Delivered(_INTRADAY, _frame(1.0, 2.0), _OPEN_NOW)]
        )
        # The account falls back to a synthetic portfolio; the order is not
        # submitted and the record reports no fill (never a fabricated one).
        assert len(records) == 1
        assert records[0]["fills"] == [None]


class TestPubSubSeam:
    def test_one_due_fetch_two_frames_two_decides_two_records(self) -> None:
        """A single due ``fetch`` publishing two frames is consumed as two
        ``decide`` calls with two decision-record entries."""

        class _DoublePublisher(StrategyBase):
            name = "double_publisher"

            def __init__(self, config=None) -> None:
                self.decide_calls: list = []
                super().__init__(config)

            def fetch(self, now: object, venue: Venue) -> None:
                # One due run: this strategy publishes two frames for its feed.
                for i in (1, 2):
                    self.publish(_DAILY, _frame(float(i), float(i) + 1.0), now=now)

            def decide(self, data: object, portfolio: object) -> list[Order]:
                self.decide_calls.append(data)
                return []

        strategy = _DoublePublisher(_config())
        venue, _client = _venue()

        # run() with a one-stamp source performs one due run: fetch publishes
        # two frames, the pipeline drains both, decide runs twice.
        asyncio.run(strategy.run(venue, source=[_OPEN_NOW]))

        assert len(strategy.decide_calls) == 2
        assert len(strategy.records) == 2
        # Both record entries carry the same due-run instant and feed key.
        assert strategy.records[0]["now"] == "2024-01-02T15:00:00"
        assert all(r["feed"] == list(_DAILY.key()) for r in strategy.records)

    def test_pump_drains_published_frames_synchronously(self) -> None:
        """The backtest seam: publish() then pump() processes the batch with no
        event loop — the deterministic path group the replay host uses."""
        strategy = _minimal()
        venue, client = _venue()

        f1 = _frame(100.0, 102.0)
        strategy.publish(_INTRADAY, f1, now=_OPEN_NOW)
        records = strategy.pump(venue)

        assert len(strategy.seen) == 1 and strategy.seen[0].equals(f1)
        assert len(records) == 1
        assert len(client.submitted) == 1

    def test_queue_full_drops_oldest_publishes_newest(self) -> None:
        """A producer outrunning its consumer at the queue cap drops the
        oldest queued frame and publishes the newest — never raising
        ``QueueFull``."""
        strategy = _minimal()
        cap = strategy._queue.maxsize
        oldest = _frame(1.0, 2.0)
        strategy.publish(_INTRADAY, oldest, now=_OPEN_NOW)  # oldest at front
        # Fill the rest of the queue exactly to its cap.
        for i in range(cap - 1):
            strategy.publish(_INTRADAY, _frame(100.0 + i, 101.0 + i), now=_OPEN_NOW)
        # One more publish past the cap must drop the oldest, not raise.
        newest = _frame(500.0, 501.0)
        strategy.publish(_INTRADAY, newest, now=_OPEN_NOW)

        drained: list = []
        while not strategy._queue.empty():
            drained.append(strategy._queue.get_nowait())

        assert len(drained) == cap
        assert not any(d.data.equals(oldest) for d in drained)
        assert any(d.data.equals(newest) for d in drained)


class TestEmitToProcessLatency:
    """Telemetry-only emit-to-process latency: exactly one aggregate
    observation per pump/run/run_sync/run_tick drain (min<=p50<=p95<=max),
    and ``emit_ns`` never appears in the decision record."""

    def test_pump_emits_one_observation_records_carry_no_emit_ns(self) -> None:
        strategy, events = _monitored()
        venue, _client = _venue()
        strategy.publish(_INTRADAY, _frame(100.0, 102.0), now=_OPEN_NOW)
        strategy.publish(_INTRADAY, _frame(102.0, 104.0), now=_OPEN_NOW)
        records = strategy.pump(venue)

        assert len(records) == 2
        assert all("emit_ns" not in r for r in records)
        obs = [e for e in events if e.get("kind") == "emit_to_process"]
        assert len(obs) == 1
        _assert_emit_to_process(obs[0])

    def test_run_sync_stamped_frames_emit_one_observation(self) -> None:
        strategy, events = _monitored()
        venue, _client = _venue()
        # A host can stamp frames too; unstamped (emit_ns=0) frames are the
        # skip case below.
        stamped = Delivered(
            _INTRADAY,
            _frame(1.0, 2.0),
            _OPEN_NOW,
            emit_ns=time.perf_counter_ns(),
        )
        records = strategy.run_sync(venue, [stamped])

        assert len(records) == 1
        assert "emit_ns" not in records[0]
        obs = [e for e in events if e.get("kind") == "emit_to_process"]
        assert len(obs) == 1
        _assert_emit_to_process(obs[0])

    def test_run_sync_unstamped_host_frames_emit_nothing(self) -> None:
        """Host-built frames without an ``emit_ns`` stamp (the backtest case)
        produce no observation."""
        strategy, events = _monitored()
        venue, _client = _venue()
        records = strategy.run_sync(
            venue, [Delivered(_INTRADAY, _frame(1.0, 2.0), _OPEN_NOW)]
        )

        assert len(records) == 1
        assert all("emit_ns" not in r for r in records)
        assert "emit_to_process" not in {e.get("kind") for e in events}

    def test_run_emits_one_observation_per_due_drain(self) -> None:
        class _PublishingMinimal(StrategyBase):
            name = "publishing_minimal"

            def fetch(self, now: object, venue: Venue) -> None:
                # One due run publishes one frame for its declared feed.
                self.publish(_DAILY, _frame(1.0, 2.0), now=now)

            def decide(self, data: object, portfolio: object) -> list[Order]:
                return []

        events: list = []
        strategy = _PublishingMinimal(_config())
        strategy._monitor_emit = events.append
        venue, _client = _venue()

        asyncio.run(strategy.run(venue, source=[_OPEN_NOW]))

        obs = [e for e in events if e.get("kind") == "emit_to_process"]
        assert len(obs) == 1
        _assert_emit_to_process(obs[0])
        assert all("emit_ns" not in r for r in strategy.records)

    def test_run_tick_emits_one_observation(self) -> None:
        strategy, events = _monitored()
        venue, _client = _venue()
        record = strategy.run_tick(
            _INTRADAY, _frame(1.0, 2.0), now=_OPEN_NOW, venue=venue
        )

        assert record is not None
        assert "emit_ns" not in record
        obs = [e for e in events if e.get("kind") == "emit_to_process"]
        assert len(obs) == 1
        _assert_emit_to_process(obs[0])

    def test_no_hook_skips_everything(self) -> None:
        """Without a monitor hook no samples accumulate and no observation is
        emitted; records stay clean and the decision path is unchanged."""
        strategy = _minimal()
        venue, _client = _venue()
        strategy.publish(_INTRADAY, _frame(1.0, 2.0), now=_OPEN_NOW)
        records = strategy.pump(venue)

        assert len(records) == 1
        assert "emit_ns" not in records[0]
        assert strategy._emit_process_samples == []


class TestClosedCursorAdvance:
    """The bar-aligned cursor seam: ``next_closed`` is pure boundary compute
    (it never advances the cursor) and ``advance_closed`` records the
    boundary only after a successful publish — so a failed data read leaves
    the same boundary re-offered on the next call."""

    def test_next_closed_is_pure_until_advance_records(self) -> None:
        """Repeated ``next_closed`` offers return the same boundary and leave
        the cursor empty; ``advance_closed`` records it and the boundary is
        then not due (dedup)."""
        from quant.strategies.example_equity.strategy import ExampleEquityStrategy

        strategy = ExampleEquityStrategy(_config())
        feed = strategy.feeds[0]
        boundary = strategy.next_closed(feed, _OPEN_NOW)
        assert boundary is not None

        # Pure computation: the same offer returns the same boundary with no
        # cursor write until the caller records the delivery.
        assert strategy.next_closed(feed, _OPEN_NOW) == boundary
        assert strategy._delivered_open == {}

        strategy.advance_closed(feed, boundary)
        assert strategy._delivered_open[feed.key()] == boundary
        # An offer at or before the recorded boundary is not due.
        assert strategy.next_closed(feed, _OPEN_NOW) is None

    def test_get_data_failure_leaves_cursor_unadvanced(self) -> None:
        """A bar-aligned fetch whose data read raises never records the
        boundary: the next call is offered the same boundary again."""
        from quant.strategies.example_equity.strategy import ExampleEquityStrategy

        class _RaisingRead:
            def get_data(self, feed, start, end, **kwargs):
                del feed, start, end, kwargs
                raise RuntimeError("data source down")

        strategy = ExampleEquityStrategy(_config())
        venue = SimpleNamespace(data_source=_RaisingRead())
        feed = strategy.feeds[0]
        boundary = strategy.next_closed(feed, _OPEN_NOW)
        assert boundary is not None

        with pytest.raises(RuntimeError):
            strategy.fetch(_OPEN_NOW, venue)

        # The raising read never reached a publish, so the cursor stays empty
        # and the same boundary is re-offered on the next call.
        assert strategy._delivered_open == {}
        assert strategy.next_closed(feed, _OPEN_NOW) == boundary

    def test_publish_then_advance_dedups_the_same_closed_bar(self) -> None:
        """The reference fetch pattern (publish, then advance) makes a second
        offer within the same closed bar a no-op — the dedup live relies on.
        """
        from quant.strategies.example_equity.strategy import ExampleEquityStrategy

        reads: list = []

        class _ServingRead:
            def get_data(self, feed, start, end, **kwargs):
                del feed, end, kwargs
                reads.append(start)
                return _frame(100.0, 102.0)

        strategy = ExampleEquityStrategy(_config())
        venue = SimpleNamespace(data_source=_ServingRead())
        feed = strategy.feeds[0]
        boundary = strategy.next_closed(feed, _OPEN_NOW)
        assert boundary is not None

        strategy.fetch(_OPEN_NOW, venue)
        assert len(strategy._delivered_open) == 1
        assert strategy._delivered_open[feed.key()] == boundary

        # The same closed bar offered again is not due: no read, no publish.
        strategy.fetch(_OPEN_NOW, venue)
        assert len(reads) == 1
