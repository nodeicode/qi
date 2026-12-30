"""
Unified Backtester — environment adapter over the backtest venue.
================================================================

Architecture (strategy-driven):

  1. **Lazy replay** — the strategy's data source is a ``BacktestDataHandler``
     that loads a series on its first read and keeps it. Nothing is declared up
     front: a strategy's ``fetch`` names what it wants at the call site.
  2. **One run** — the backtester is this run's composition root: it builds the
     replay handler and, when the caller supplies ``strategy_build``, constructs
     the strategy with that handler (a strategy passed ready-made keeps the
     handler its own constructor was given). Then
     ``asyncio.run(strategy.run(venue))`` consumes
     the strategy's ``fetch`` serially, dispatches each frame through the
     author body ``decide``, and submits typed orders to the backtest venue's
     execution client (the fill seam) — the exact same code path the live
     trader runs.
  3. **Fill simulation** — ``BacktestExecutionClient.submit`` prices fills in
     tradable space, end-of-run ``force_close_remaining`` closes stragglers,
     and the run ledger (positions, trade log, running equity) feeds
     ``Backtester.compute_equity_curve`` / ``calculate_performance_metrics``.

A single ``run_backtest`` drives everything.

A run is described by explicit knobs, not by a strategy config: the starting
capital, the warm-up window, the feed delay and the slippage the simulated
fills assume. A strategy owns its own config object and the driver never reads
it — a run that wants to mirror a strategy's live assumptions passes the same
numbers here.

Usage
-----
>>> from quant.backtest import Backtester
>>> bt = Backtester(strategy, "2024-01-01", "2024-06-01", "SPY")
>>> trades = bt.run_backtest()
>>> bt.compute_equity_curve()
>>> metrics = bt.calculate_performance_metrics()

A strategy that reads bars needs this run's replay handler, which does not
exist until the run starts. Pass ``strategy_build`` instead of an instance and
the backtester constructs the strategy with it::

>>> bt = Backtester(
...     None,
...     "2024-01-01",
...     "2024-06-01",
...     "SPY",
...     strategy_build=lambda env: MyStrategy(bars=env.handlers["bars"]),
... )
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

import pandas as pd

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.backtest.base_backtest import BaseBacktester
from quant.core import StrategyBase
from quant.venue import (
    BacktestExecutionClient,
    registered_venues,
    venue_by_name,
    venue_registered,
)


@dataclass(frozen=True)
class BacktestEnv:
    """What the backtester hands a ``strategy_build`` callable.

    ``handlers`` maps the data role a strategy reads ("bars", "quotes", …) to
    this run's replay handler for it, so a builder hands over as many as its
    strategy declares and the strategy itself only ever sees constructor
    arguments. ``window`` is the ``(preload_start, end_date)`` span those
    handlers serve (pre-run bars feed lookback only) and ``start`` / ``end`` the
    run window as the driver holds it. The environment carries no config: a
    strategy's config is its own object, and the builder already knows it.
    """

    handlers: dict[str, BacktestDataHandler]
    window: tuple[str, str]
    start: str
    end: str


class Backtester(BaseBacktester):
    """Unified backtester driving ``strategy.run(venue)`` via the backtest venue."""

    def __init__(
        self,
        strategy,
        start_date: str,
        end_date: str,
        ticker: str,
        *,
        initial_capital: float = 100_000.0,
        preload_days: int = 60,
        data_delay: int = 0,
        slippage: float = 0.001,
        strategy_build: Callable[[BacktestEnv], StrategyBase] | None = None,
        data_handlers: Mapping[str, Any] | None = None,
        data_handler=None,
        portfolio=None,
        venue: str = "backtest",
        verbose: bool = False,
    ):
        if strategy is None and strategy_build is None:
            raise ValueError(
                "Backtester needs a strategy: pass the instance to run, or a "
                "strategy_build callable that constructs one with this run's "
                "replay handler (strategy_build=lambda env: "
                'Strategy(bars=env.handlers["bars"]))'
            )
        super().__init__(
            strategy,
            start_date,
            end_date,
            ticker,
            initial_capital=initial_capital,
            preload_days=preload_days,
            data_delay=data_delay,
            slippage=slippage,
            data_handler=data_handler,
            verbose=verbose,
        )
        # How this run constructs its strategy, when the caller did not hand one
        # ready-made: the replay handlers exist only once the run starts, so a
        # bar-reading strategy has to be built inside ``_simulate``.
        self._strategy_build = strategy_build
        # One replay handler per data role this run can serve. The run injects
        # them by name, exactly as the live trader injects its broker-backed
        # handlers, so the same strategy reads the same roles in both
        # environments. Defaults to the single bars role the driver has always
        # served.
        self._data_handlers = dict(data_handlers or {"bars": self.data_handler})

        # The account the author body sizes/exits against:
        # simulated fills stream into this Portfolio through the venue client,
        # and the strategy injects its read-only view into ``decide``. Defaults
        # to a private portfolio so non-portfolio runs still close positions.
        self.portfolio = portfolio
        if self.portfolio is None:
            from quant.portfolio import Portfolio  # noqa: PLC0415

            self.portfolio = Portfolio(starting_equity=self.initial_capital)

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
        # venue; its execution client is wired in ``_simulate``, which also
        # builds the strategy when the caller supplied ``strategy_build``.
        self._venue = venue_by_name("backtest")
        self.venue = self._venue.id

        if verbose:
            _verbose_handler = logging.StreamHandler()
            _verbose_handler.setFormatter(
                logging.Formatter(
                    "%(asctime)s - %(levelname)s - %(name)s - %(message)s"
                )
            )
            for _log_name in ("quant.core.strategy", "quant.backtest", "quant.data"):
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
        # The run's data source, wired in ``_simulate``. Held on the driver so
        # ``_build_execution_client`` keeps its parameterless signature — a
        # subclass that overrides it must not have to mirror a new argument.
        self._source: BacktestDataHandler | None = None

        # Deterministic decision records produced by the run (one per
        # dispatched frame) — the replay/determinism artifact.
        self.records: list[dict] = []

    # ==================================================================
    # Public API
    # ==================================================================

    def run_backtest(self) -> pd.DataFrame:
        """Drive the strategy's own run over the seeded venue.

        1. Build the per-run replay data handler and, when ``strategy_build``
           was supplied, construct the strategy with it.
        2. Wire the venue's execution client.
        3. ``strategy.run(venue)`` → the venue simulates fills for each frame.
        """
        self._simulate()
        self.log_reason_statistics()
        return pd.DataFrame(self.trade_log)

    # ==================================================================
    # Data preparation — mirrors the live data source, per subscription
    # ==================================================================

    @property
    def preload_start(self) -> str:
        """The earliest instant this run may serve (lookback opens before it)."""
        return (
            pd.Timestamp(self.start_date) - pd.Timedelta(days=self.preload_days)
        ).isoformat()

    # ==================================================================
    # Core loop — one strategy.run over the seeded venue
    # ==================================================================

    def _build_execution_client(self) -> BacktestExecutionClient:
        """Bundle the run ledger + the price source into the backtest fill engine."""
        client = BacktestExecutionClient(
            data_delay=self.data_delay,
            slippage_factor=self.slippage,
            ticker=self.ticker,
            logger=self.logger,
            source=self._source,
            window=(self.preload_start, self.end_date),
            active_positions=[],
            trade_log=self.trade_log,
            starting_equity=self._running_equity,
            running_equity=self._running_equity,
            portfolio=self.portfolio,
            venue=self.venue,
            update_reason_stats=self.update_reason_stats,
        )
        return client

    def _simulate(self) -> None:
        """Seed the venue and run the strategy once — full live parity.

        The strategy's own ``run`` executes identically here and in
        ``trader.py``; the backtest venue's execution client is the fill seam
        it submits to, and owns the end-of-run forced-close.
        """
        # One replay handler per named role, each loading lazily from its own
        # source: first read pulls a series once, later reads serve the resident
        # frame. Nothing is declared ahead of the run, so there is no basket to
        # prefetch and none to keep in sync.
        window = (self.preload_start, self.end_date)
        handlers: dict[str, BacktestDataHandler] = {}
        for role, handler in self._data_handlers.items():
            loader = getattr(handler, "get_data", None)
            if not callable(loader):
                raise TypeError(
                    f"data handler for role {role!r} exposes no get_data; a "
                    "backtest role needs an object that answers a series read"
                )
            handlers[role] = BacktestDataHandler(loader=loader, window=window)
        if "bars" not in handlers:
            # The fill engine prices every simulated order from the bars role.
            raise ValueError(
                f"backtest data roles must include 'bars' (got {sorted(handlers)})"
            )
        self._source = handlers["bars"]
        # The strategy owns whatever handlers it reads: the replay handler is
        # injected at construction, so ``fetch`` reads the run window exactly as
        # a live strategy reads its broker-backed handler, and a strategy that
        # reads nothing simply ignores it. The venue stays identity + session +
        # account + execution and holds no data.
        if self._strategy_build is not None:
            self.strategy = self._strategy_build(
                BacktestEnv(
                    handlers=handlers,
                    window=(self.preload_start, self.end_date),
                    start=self.start_date,
                    end=self.end_date,
                )
            )
        execution_client = self._build_execution_client()
        self._venue.execution_client = execution_client

        self.records = list(
            asyncio.run(
                self.strategy.run(
                    self._venue,
                    run_start=pd.Timestamp(self.start_date),
                )
            )
        )

        # Close positions still active at end of the backtest window.
        execution_client.force_close_remaining()
        # Sync ledger results back to the backtester.
        self._running_equity = execution_client.running_equity
