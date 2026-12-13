"""
Unified Backtester — environment adapter over the backtest venue.
================================================================

Architecture (declarative, strategy-dataflow):

  1. **Data prefetch** — each declared feed (one ``(venue, symbol, datatype,
     cadence)`` identity) is fetched once upfront via ``_prefetch_data`` and
     seeded into a per-run ``BacktestDataHandler`` (replay, no re-parse per bar).
  2. **Synchronous producer** — the union of the feeds' closed-bar timestamps
     (``_timeline``) drives ``StrategyBase.run(venue, [stamp])`` per tick: run
     calls the strategy's ``fetch`` (its cadence/data entry), then drains the
     published frames through the author body ``decide`` and venue order
     submission in the same task — the exact one-pipeline path the live
     supervisor runs.
  3. **Fill simulation** — ``BacktestExecutionClient.submit`` prices fills in
     tradable space, end-of-run ``force_close_remaining`` closes stragglers,
     and the run ledger (positions, trade log, running equity) feeds
     ``Backtester.compute_equity_curve`` / ``calculate_performance_metrics``.

A single ``run_backtest`` drives everything.

Usage
-----
>>> from quant.backtest import Backtester
>>> bt = Backtester(config, strategy, "2024-01-01", "2024-06-01", "SPY")
>>> trades = bt.run_backtest()
>>> bt.compute_equity_curve()
>>> metrics = bt.calculate_performance_metrics()
"""

from __future__ import annotations

import asyncio
import logging

import pandas as pd

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.backtest.base_backtest import BaseBacktester
from quant.data._shapes import Feed
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue import (
    BacktestExecutionClient,
    registered_venues,
    venue_by_name,
    venue_registered,
)
from quant.venue.base import to_utc_naive


class Backtester(BaseBacktester):
    """Unified backtester driving ``StrategyBase.run`` via the backtest venue."""

    def __init__(
        self,
        config: BaseStrategyConfig,
        strategy,
        start_date: str,
        end_date: str,
        ticker: str,
        verbose: bool = False,
        data_handler=None,
        portfolio=None,
        venue: str = "backtest",
    ):
        super().__init__(
            config, strategy, start_date, end_date, ticker, verbose, data_handler
        )

        # The account the author body sizes/exits against:
        # simulated fills stream into this Portfolio through the venue client,
        # and the engine injects its read-only view into ``decide``. Defaults to
        # a private portfolio so non-portfolio runs still close positions.
        self.portfolio = portfolio
        if self.portfolio is None:
            from quant.portfolio import Portfolio  # noqa: PLC0415

            self.portfolio = Portfolio(starting_equity=float(self.initial_capital))

        # Resolve the declared venue id at construction (Venue resolved from the
        # strategy declaration): a registered id builds a run
        # and an unknown id fails loudly with the registered ids.
        _declared = getattr(strategy, "venue", "") or getattr(
            getattr(strategy, "config", None), "venue", ""
        )
        _declared_id = _declared or venue or "backtest"
        if not venue_registered(_declared_id):
            raise ValueError(
                f"Unknown venue {_declared_id!r}; registered venues: "
                f"{registered_venues()}"
            )
        # The run always fills through the deterministic simulation-timeline
        # venue; its data source / execution client are wired in ``_simulate``.
        self._venue = venue_by_name("backtest")
        self.venue = self._venue.id

        if verbose:
            _verbose_handler = logging.StreamHandler()
            _verbose_handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s - %(levelname)s - %(name)s - %(message)s"
                )
            )
            for _log_name in ("quant.core", "quant.backtest", "quant.data"):
                _lg = logging.getLogger(_log_name)
                _lg.setLevel(logging.WARNING)
                if not any(
                    isinstance(h, logging.StreamHandler)
                    and "%(name)s" in getattr(h.formatter, "_fmt", "")
                    for h in _lg.handlers
                ):
                    _lg.addHandler(_verbose_handler)
            for _attr in ("logger", "_log"):
                _strat_log = getattr(self.strategy, _attr, None)
                if isinstance(_strat_log, logging.Logger):
                    _strat_log.setLevel(logging.INFO)
                    if not any(
                        isinstance(h, logging.StreamHandler)
                        and "%(name)s" in getattr(h.formatter, "_fmt", "")
                        for h in _strat_log.handlers
                    ):
                        _strat_log.addHandler(_verbose_handler)
                    break

        # Simulation state.
        self._running_equity: float = float(self.initial_capital)

        # Raw 1h manage frame the execution client prices fills from (tradable).
        self._df_manage: pd.DataFrame = pd.DataFrame()
        # ``(Feed, frame)`` pairs fed by ``_prefetch_data`` and seeded
        # into the per-run data handler in ``_simulate``.
        self._feed_frames: list[tuple[Feed, pd.DataFrame]] = []

    # ==================================================================
    # Public API
    # ==================================================================

    def run_backtest(self) -> pd.DataFrame:
        """Drive the strategy-owned run path over the feed timeline.

        1. Prefetch each declared feed's window (replay buffers).
        2. Seed the per-run data handler + wire the venue.
        3. Per closed-bar stamp: ``StrategyBase.run`` → the venue simulates fills.
        """
        self._prefetch_data()
        self._simulate()
        self.log_reason_statistics()
        return pd.DataFrame(self.trade_log)

    # ==================================================================
    # Declared surface resolution
    # ==================================================================

    def _resolve_feeds(self) -> list[Feed]:
        config = getattr(self.strategy, "config", None)
        feeds = list(getattr(config, "feeds", None) or [])
        if not feeds:
            feeds = list(getattr(self.strategy, "feeds", None) or [])
        return [f for f in feeds if isinstance(f, Feed)]

    # ==================================================================
    # Data preparation — mirrors the live data source, per subscription
    # ==================================================================

    def _prefetch_data(self) -> None:
        """Fetch each declared feed's window once (no re-parse per bar).

        The signal cadence's bars also seed the raw manage frame the execution
        client prices tradable-space fills from.
        """
        feeds = self._resolve_feeds()
        preload_start = (
            pd.Timestamp(self.start_date) - pd.Timedelta(days=self.config.PRE_LOAD_DAYS)
        ).isoformat()
        for feed in feeds:
            frame = self._fulfill(feed, preload_start, self.end_date)
            self._feed_frames.append((feed, frame))
        # Tradable-space manage frame is the signal feed's own bars (the
        # execution client prices raw fills from it). No feed -> nothing
        # to trade -> an empty manage frame.
        self._df_manage = (
            self.data_handler.get_data(feeds[0], preload_start, self.end_date)
            if feeds
            else pd.DataFrame()
        )
        if self._df_manage is not None and not self._df_manage.empty:
            self._df_manage = self._df_manage.sort_index()
        elif self._df_manage is None:
            self._df_manage = pd.DataFrame()

    def _fulfill(self, feed: Feed, start: str, end: str) -> pd.DataFrame:
        """Fulfill one feed over ``[start, end]`` on the injected handler."""
        frame = self.data_handler.get_data(feed, start, end)
        if frame is None:
            return pd.DataFrame()
        return frame.sort_index()

    # ==================================================================
    # Core loop — drives StrategyBase.run per closed-bar stamp
    # ==================================================================

    def _build_execution_client(self) -> BacktestExecutionClient:
        """Bundle the run ledger + raw bar frames into the backtest fill engine."""
        client = BacktestExecutionClient(
            config=getattr(self.strategy, "config", self.config),
            ticker=self.ticker,
            logger=self.logger,
            df_manage=self._df_manage,
            active_positions=[],
            trade_log=self.trade_log,
            starting_equity=self._running_equity,
            running_equity=self._running_equity,
            portfolio=self.portfolio,
            venue=self.venue,
            update_reason_stats=self.update_reason_stats,
        )
        return client

    def _timeline(self) -> list[pd.Timestamp]:
        """Sorted union of closed-bar timestamps (>= run start) across feeds.

        This is the cadence the per-bar loop iterates; the engine's per-feed
        cadence gate then decides which feeds are due on each tick, so a
        manage-resolution tick between signal bars simply skips the signal work.
        """
        start = pd.Timestamp(self.start_date)
        stamps: set[pd.Timestamp] = set()
        for _feed, frame in self._feed_frames:
            if frame is None or frame.empty:
                continue
            for idx in frame.index:
                ts = to_utc_naive(pd.Timestamp(idx))
                if ts >= start:
                    stamps.add(pd.Timestamp(ts))
        return sorted(stamps)

    def _simulate(self) -> None:
        """Synchronous producer driving ``StrategyBase.run`` — live parity.

        The strategy-owned run path executes identically here and in the live
        supervisor; the backtest venue's execution client is the fill seam it
        submits to, and owns the end-of-run forced-close. Per closed-bar stamp
        the strategy's ``run`` calls ``fetch`` (its cadence/data entry) and then
        drains the published frames through the author body in the same task —
        no real asyncio interleaving, so deterministic frame order is the
        published order.
        """
        data_handler = BacktestDataHandler(
            df_signals=pd.DataFrame(),
            df_manage=pd.DataFrame(),
            signal_interval="",
            manage_interval="",
        )
        # Replay the pre-fetched feed buffers (fed once in
        # ``_prefetch_data``) so the strategy's fetch reads them with no re-parse.
        for feed, frame in self._feed_frames:
            data_handler.seed(feed, frame)
        self._venue.data_source = data_handler
        execution_client = self._build_execution_client()
        self._venue.execution_client = execution_client

        for ts in self._timeline():
            # ``asyncio.run`` starts a fresh loop per stamp: fetch publishes
            # into the queue and pump drains decide in one task, so no event-loop
            # interleaving can reorder the deterministic backtest frames.
            asyncio.run(self.strategy.run(self._venue, [ts]))

        # Close positions still active at end of the backtest window.
        execution_client.force_close_remaining()
        # Sync ledger results back to the backtester.
        self._running_equity = execution_client.running_equity
