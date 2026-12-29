#!/usr/bin/env python
"""
Unified Trader — thin venue orchestrator over per-strategy runs.

Deploys self-contained modular strategies on one event loop. Each strategy
declares a venue (``config.venue``); the trader resolves **one venue per
declared id** (the venue itself owns broker auth, account/portfolio access,
ordering, and its session — never market data) and starts that strategy's run
as a task on the one process-wide loop: a single daemon thread serves
``strategy.run(venue, stop=stop_event)`` for every strategy in the book,
awaited exactly once. Delivery is push — the strategy's own ``fetch`` awaits
the bars its data source settles, and a run that is waiting holds no thread —
so nothing polls a strategy, ticks it, or restarts it: there is no shared
heartbeat and no engine clock on the strategy path. The trader builds one
broker-backed data source per venue id and injects it onto every strategy that
venue serves, so each strategy owns the source it reads. The trader holds no
broker objects, data handlers, wallets, or session trackers beyond that
per-venue source registry: the broker account via the venue's account access is
the source of truth for live state, and no local ``trader_state.json`` snapshot
is read or written.

The supervisor's own loop is a *config plane*, not a strategy plane: its only
periodic act is polling the runtime-config backend. A config change is applied
on the strategy loop, so the strategy book can never mutate in the middle of a
strategy's decision.

Supported live strategy shape (parity with backtest):
    declares typed instruments and a venue, with a config carrying DATA_DELAY
    (backtest fill-clock delay in minutes, for parity with a delayed live
    feed) — then implements ``fetch`` (an async generator reading the
    strategy's own injected data source and yielding one ``Delivered`` frame
    per decision) and the single author body ``decide(data, portfolio)`` that
    generates entries and evaluates the portfolio's open positions for exits.
    No internal data fetches inside the author body; data arrives on the
    strategy's own fetch schedule.

Reference strategy: example_equity (1h bar subscription).

Usage:
    python trader.py
"""

import asyncio
import atexit
import concurrent.futures
import contextlib
import functools
import logging
import os
import threading
from collections.abc import Callable
from typing import Any, ClassVar, cast

from quant.config import ConfigSource, ConfigSync, EnvConfigSource, FileConfigSource
from quant.core import StrategyBase
from quant.data.data_handler import AlpacaDataHandler

# -----------------------------------------------------------------------------
# Imports
# -----------------------------------------------------------------------------
from quant.live.strategy_loader import load_strategies
from quant.live.utils import resolve_env, setup_logging
from quant.observability import MonitorEmit
from quant.venue import AlpacaVenue, venue_by_name

# -----------------------------------------------------------------------------
# Logging Setup
# -----------------------------------------------------------------------------
logger = logging.getLogger(__name__)


def cleanup():
    logger.info("Shutting down trader...")
    logging.shutdown()


# -----------------------------------------------------------------------------
# One strategy loop — every run is a task on one thread
# -----------------------------------------------------------------------------
# A live strategy awaits its data source, so a waiting run holds no thread.
# Giving every run a task on one shared loop therefore costs one thread for the
# whole strategy book instead of one per strategy, and gives the trader one
# place to mutate that book safely: work scheduled on this loop runs between a
# strategy's awaits, never inside one of its decisions.
#
# Two waits are bounded, and they are the only ones: stopping a run waits for
# it to end, and marshaling work onto the loop waits for that work. Neither is
# a poll — nothing re-checks a strategy and nothing sleeps on the data path.

#: Bound on waiting for a stopped run to end before the stop is reported stuck.
_STOP_WAIT_SECONDS = 10.0
#: Bound on waiting for work marshaled onto the strategy loop to run.
_LOOP_CALL_SECONDS = 30.0


class _StrategyLoop:
    """The one strategy loop and the daemon thread that serves it.

    Held in one object so starting and stopping the loop is a guarded
    attribute update rather than module-global rebinding: the pair must change
    together, and a caller that finds it already running gets it back
    untouched.
    """

    loop: ClassVar[asyncio.AbstractEventLoop | None] = None
    thread: ClassVar[threading.Thread | None] = None
    lock: ClassVar[threading.Lock] = threading.Lock()


def _drain_loop(loop: asyncio.AbstractEventLoop) -> None:
    """Cancel whatever a stopped loop still holds, then close it.

    Runs on the loop's own thread after ``run_forever`` returns, where the loop
    is not running but can still be driven to completion — a task left pending
    would otherwise be destroyed with a warning instead of ending.
    """
    pending = asyncio.all_tasks(loop)
    for task in pending:
        task.cancel()
    if pending:
        loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
    loop.run_until_complete(loop.shutdown_asyncgens())
    loop.close()


def _ensure_loop() -> asyncio.AbstractEventLoop:
    """Return the loop every strategy run is a task on, starting it once.

    The loop lives on its own daemon thread and outlives any single run, so a
    run that is awaiting a bar costs no thread. Idempotent: once the loop is
    running every caller gets the same loop back.
    """
    with _StrategyLoop.lock:
        existing = _StrategyLoop.loop
        serving_thread = _StrategyLoop.thread
        if existing is not None and (
            serving_thread is not None and serving_thread.is_alive()
        ):
            return existing
        loop = asyncio.new_event_loop()
        serving = threading.Event()

        def _serve() -> None:
            asyncio.set_event_loop(loop)
            # Announces the loop from inside its own thread, so a caller that
            # marshals work immediately afterwards knows the loop will run it.
            loop.call_soon(serving.set)
            try:
                loop.run_forever()
            finally:
                _drain_loop(loop)

        thread = threading.Thread(target=_serve, name="strategy-loop", daemon=True)
        _StrategyLoop.loop, _StrategyLoop.thread = loop, thread
        thread.start()
        serving.wait(timeout=_STOP_WAIT_SECONDS)
        if not serving.is_set():
            raise RuntimeError("strategy loop did not start")
        return loop


def _stop_loop() -> None:
    """Stop the strategy loop, join its thread, and forget it. Idempotent.

    Every run must already be stopped: this ends the loop the tasks live on, so
    anything still scheduled there is cancelled as the loop drains.
    """
    with _StrategyLoop.lock:
        loop, thread = _StrategyLoop.loop, _StrategyLoop.thread
        _StrategyLoop.loop, _StrategyLoop.thread = None, None
    if loop is None:
        return
    with contextlib.suppress(RuntimeError):
        # ``RuntimeError`` means the loop already stopped and refused the
        # request — the state this function exists to reach.
        loop.call_soon_threadsafe(loop.stop)
    if thread is not None and thread.is_alive():
        thread.join(timeout=_STOP_WAIT_SECONDS)


def _on_loop_thread() -> bool:
    """True when the caller is already running on the strategy loop's thread."""
    thread = _StrategyLoop.thread
    return thread is not None and threading.current_thread() is thread


def _call_on_loop[T](fn: Callable[[], T]) -> T:
    """Run ``fn`` on the strategy loop and return its result.

    Everything that creates or drops a worker and every config reconcile runs
    here, so a strategy-book mutation can never land in the middle of a
    strategy's decision: the loop runs one piece of synchronous work at a time,
    and a decision only yields at an await. A caller already on the loop runs
    ``fn`` inline — marshaling onto itself would deadlock — while any other
    caller (the supervisor) waits for the work, bounded, so it never observes a
    half-applied book.
    """
    loop = _ensure_loop()
    if _on_loop_thread():
        return fn()

    async def _marshalled() -> T:
        return fn()

    future = asyncio.run_coroutine_threadsafe(_marshalled(), loop)
    try:
        return future.result(timeout=_LOOP_CALL_SECONDS)
    except concurrent.futures.TimeoutError:
        # The loop accepted the work but is not running it (a strategy blocking
        # the loop synchronously): report the stall instead of waiting forever.
        logger.error(
            "strategy loop did not run scheduled work within %gs",
            _LOOP_CALL_SECONDS,
        )
        raise


def _strategy_venue_id(strategy) -> str:
    """The venue id a strategy trades through: declared ``config.venue`` /
    class attr, falling back to the live default ``alpaca``. Only a real
    non-empty *string* is a venue id; a mock/absent attribute (e.g. a test
    double) resolves to the shared live venue."""
    raw = getattr(strategy, "venue", "") or getattr(
        getattr(strategy, "config", None), "venue", ""
    )
    if isinstance(raw, str) and raw:
        return raw
    return "alpaca"


def _build_one_venue(vid, group, *, clients=None, logger=None) -> Any:
    """Construct one live ``Venue`` for a single venue id and its strategies.

    ``alpaca`` builds the self-contained ``AlpacaVenue`` (owns auth, account,
    ordering, session); any other registered live venue is constructed with the
    same kwargs so an unknown/unsupported id fails loudly. Only called for a
    venue id with no existing instance (boot, or a config update that
    introduces a brand-new venue). No data source is built or handed here: a
    venue serves no market data, and the trader injects each strategy's own
    source separately.
    """
    log = logger or logging.getLogger(__name__)
    try:
        if vid == "alpaca":
            # Construction needs live credentials, which this boot path expects.
            return AlpacaVenue(strategies=group, clients=clients, logger=log)
        return venue_by_name(vid, strategies=group, clients=clients, logger=log)
    except TypeError as e:
        # A registered id that cannot be constructed with the live kwargs (the
        # backtest venue, or a session-only stub) is a config error with a
        # recognisable fix; say so instead of surfacing a bare signature error.
        log.error(
            "venue %r is not constructible as a live venue (%s); declare a "
            'live venue id on the strategy config (e.g. venue="alpaca")',
            vid,
            e,
        )
        raise
    except Exception as e:
        log.error("Failed to build live venue %r: %s", vid, e)
        raise


# -----------------------------------------------------------------------------
# Runtime-config backend selection (config is local-first)
# -----------------------------------------------------------------------------
# Configuration is local-first: the SDK runs with zero cloud dependency by
# default, reading live config only from local file/env backends and treating
# the SSM cloud backend as an opt-in production path.
# Backend selection is by configuration. SSM is opt-in (production path,
# requires the quant[ssm] extra); the default is the local file watch so a
# zero-AWS runtime starts with no cloud config dependency.
#   QI_CONFIG_BACKEND=file|env|ssm   explicit backend
#   QI_CONFIG_FILE=<path>            local JSON config file (file backend)
#   QI_CONFIG_JSON=<json>            inline JSON config (env backend)
#   QI_AWS_REGION=<region>           SSM region override (default: IMDS)
_CONFIG_BACKENDS = frozenset({"file", "env", "ssm"})


def _resolve_config_backend() -> str:
    """Resolve the runtime-config backend name from the environment.

    Explicit ``QI_CONFIG_BACKEND`` wins; otherwise an inline ``QI_CONFIG_JSON``
    selects the env backend; otherwise the local file backend is the default
    (an absent file is a silent no-config start, still zero-AWS).
    """
    explicit = os.environ.get("QI_CONFIG_BACKEND", "").lower()
    if explicit:
        if explicit not in _CONFIG_BACKENDS:
            raise ValueError(
                f"unknown QI_CONFIG_BACKEND {explicit!r}; "
                f"expected one of {sorted(_CONFIG_BACKENDS)}"
            )
        return explicit
    if os.environ.get("QI_CONFIG_JSON") is not None:
        return "env"
    return "file"


def _config_backend_present(source: ConfigSource) -> bool:
    """True when the selected config backend exists and should have a payload.

    The documented zero-AWS no-config start is legitimate only when no local
    file or inline env var exists; an existing file, a set env var, or an
    explicitly selected SSM parameter means the backend is present — so a
    first poll that returns nothing is a real boot problem, not a quiet start.
    Each backend reports its own presence via ``ConfigSource.present()``
    instead of the runtime reaching into backend internals.
    """
    return source.present()


# -----------------------------------------------------------------------------
# Unified Trader Class
# -----------------------------------------------------------------------------
class UnifiedTrader:
    """Thin venue orchestrator: one loop, one task per strategy, no polling.

    Boot resolves one venue per declared venue id, builds that venue's data
    source, and starts each strategy's run as a task on the shared loop. A run
    lasts until it is stopped; nothing here ticks, polls, or restarts one — a
    run that ends on its own is reported and left finished. The supervisor's
    only periodic act is the runtime-config poll (the config plane, which never
    gates a strategy's bars), and a config change is applied on the loop so it
    cannot mutate the strategy book mid-decision.
    """

    def __init__(self, *, logger: logging.Logger | None = None) -> None:
        self.logger = logger or logging.getLogger(__name__)

        # Build the runtime-config backend selected by configuration and wrap
        # it in the generic ConfigSync shell (a passive poller: no threads, no
        # callbacks; the supervisor calls poll() periodically and applies any
        # change synchronously).
        backend = _resolve_config_backend()
        if backend == "ssm":
            _env = resolve_env(self.logger)
            _ssm_param = f"/trading/{_env}/strategies_config"
            from quant.config.ssm import (  # noqa: PLC0415  # defers boto3
                SSMConfigSource,
            )

            _source = SSMConfigSource(
                param_name=_ssm_param,
                region_name=os.environ.get("QI_AWS_REGION") or None,
                logger=self.logger,
            )
        elif backend == "env":
            _source = EnvConfigSource()
        else:
            _source = FileConfigSource(
                path=os.environ.get("QI_CONFIG_FILE", "strategies_config.json")
            )
        self.config_sync = ConfigSync(source=_source, logger=self.logger)

        # Initial config load. A silent no-config start is the documented
        # zero-AWS state only when no backend is present; a configured backend
        # that yields nothing on the first poll is a boot problem the operator
        # must see — announce it prominently.
        first_config = self.config_sync.poll()
        if first_config is None and _config_backend_present(_source):
            self.logger.error(
                "[BOOT] config backend '%s' produced no usable payload on the "
                "first poll (invalid/empty payload or backend error) — the "
                "trader is starting with ZERO strategies; fix the backend "
                "payload and restart.",
                _source.name,
            )
        self.config = first_config or {"strategies": []}

        # Broker auth ledger is built once (venue-owned) and used both to
        # validate strategy client keys at load and to wire each venue's
        # execution client.
        from quant.venue.alpaca import (  # noqa: PLC0415  # heavy alpaca import kept lazy
            build_alpaca_clients,
        )

        self.clients = build_alpaca_clients(self.logger)

        # One broker-backed data source per venue id, owned by the trader and
        # injected onto every strategy that venue serves — the strategy holds
        # its own source, the venue holds none. A source is built once per
        # venue id and reused across config updates, so re-binding strategies
        # never reopens credentials or discards a warm stream.
        self._data_sources: dict[str, AlpacaDataHandler] = {}

        # Load strategies (validating client keys against the ledger) and
        # resolve one venue per declared venue id. ``raise_on_empty`` makes a
        # config that declared strategies but loaded none fail loudly at boot.
        self.strategies = load_strategies(
            self.config, self.clients, self.logger, raise_on_empty=True
        )
        self.venues, self.venue_for, self._strategies_by_venue = self._build_venues()

        # One telemetry configuration for metrics, logs and traces: the call
        # resolves the exporter once, builds one Resource all three signals
        # share, and bridges these loggers to the logs lane (additively — their
        # console/file handlers keep running). On by default; MONITOR=0 is the
        # hard off switch. With no exporter configured the sink is None and
        # every span hook below stays a zero-cost no-op. quant never imports
        # quant.live.monitor above this wiring point.
        self._monitor_emit: MonitorEmit | None = None
        self._monitor_enabled = os.environ.get("MONITOR", "1") == "1"
        if self._monitor_enabled:
            from quant.live.monitor import (  # noqa: PLC0415  # defers the quant[otel] extra
                configure_telemetry,
            )

            self._monitor_emit = configure_telemetry(
                loggers=(self.logger, logging.getLogger(StrategyBase.__module__)),
            )
            if self._monitor_emit is None:
                self.logger.warning(
                    "[MONITOR] no telemetry exporter configured; telemetry is a "
                    "no-op. Set OTEL_EXPORTER_OTLP_ENDPOINT (or "
                    "QI_MONITOR_EXPORTER) and install `quant[otel]` to enable "
                    "end-to-end monitoring."
                )
        else:
            self.logger.info("[MONITOR] disabled (set MONITOR=1 to enable)")

        # Worker bookkeeping, filled in ``run``: one task per strategy on the
        # shared strategy loop, plus the stop event that ends its run. A live
        # run awaits its source, so a worker is a task, not a thread — the
        # loop's single thread serves the whole book.
        self._stops: dict[str, threading.Event] = {}
        self._workers: dict[str, asyncio.Task[Any]] = {}

        self.logger.info("Trading Clients loaded: %s", list(self.clients.keys()))

    # -------------------------------------------------------------------------
    # Venue construction helpers
    # -------------------------------------------------------------------------
    def _build_venues(self):
        """(re)resolve venues/venue_for/groupings from the current strategy set.

        Called at boot (all venues new) and again after a config update. An
        already-built venue id is **reused** (same execution client, so a config
        update never reopens credentials); only genuinely new venue ids are
        constructed. Each reused venue's execution-client strategy basket is
        resynced to the now-current group. Only venue bindings are reassigned;
        venue-owned portfolios are re-derived on the next account refresh.

        This is also where every strategy is handed its data source: the
        strategy owns the source and reads it from ``fetch``, so a config update
        that adds a strategy re-binds the new instance to its venue's source
        rather than leaving it without one.
        """
        # Existing venues are retained (even when a group is briefly empty) so
        # a later config update that re-introduces the id reuses the venue's
        # execution client and its data source instead of re-opening
        # credentials.
        existing: dict[str, Any] = getattr(self, "venues", None) or {}
        grouped: dict[str, list] = {}
        for s in self.strategies:
            grouped.setdefault(_strategy_venue_id(s), []).append(s)
        venues: dict[str, Any] = dict(existing)
        for vid, group in grouped.items():
            venue = existing.get(vid)
            if venue is None:
                venue = _build_one_venue(
                    vid, group, clients=self.clients, logger=self.logger
                )
            venues[vid] = venue
            source = self._data_sources.get(vid)
            if source is None:
                source = AlpacaDataHandler(clients=self.clients)
                self._data_sources[vid] = source
            for strategy in group:
                strategy.data = source
            basket = getattr(
                getattr(venue, "execution_client", None), "_strategies", None
            )
            if basket is not None:
                basket[:] = list(group)
        venue_for: dict[str, Any] = {
            s.name: venues[_strategy_venue_id(s)] for s in self.strategies
        }
        return venues, venue_for, grouped

    def _stop_streams(self) -> None:
        """Stop every strategy data source's live stream. Shutdown only.

        Each data source owns its own stream lifecycle; the supervisor just asks
        it to stop. Provisioning is lazy and per read, so there is no basket to
        keep aligned while running — only something to tear down at the end.
        """
        for vid, source in self._data_sources.items():
            stop = getattr(source, "stop_streams", None)
            if callable(stop):
                try:
                    stop()
                except Exception:  # pragma: no cover - defensive shutdown path
                    self.logger.warning("failed to stop streams for %s", vid)

    def _apply_config_update(self, new_config: dict[str, Any]) -> None:
        """Apply one config payload to the running book, on the strategy loop.

        The reconcile mutates the strategy book, the venue bindings and the
        worker set, so it runs on the strategy loop: that is the one place a
        mutation cannot land in the middle of a strategy's decision, because
        the loop runs one piece of synchronous work at a time. Called from the
        supervisor thread (the config poll) the work is marshaled onto the loop
        and waited for, so the supervisor never reads a half-applied book; a
        caller already on the loop runs it inline.
        """
        _call_on_loop(lambda: self._reconcile_book(new_config))

    def _reconcile_book(self, new_config: dict[str, Any]) -> None:
        """The reconcile itself: compute the change, then apply it in order.

        **Added** — new base name: fresh instance + worker + venue binding.
        **Removed** — base name gone from config: worker stopped, instance
        dropped (positions stay on the broker, the source of truth).
        **Changed** — overrides applied in-place (the live instance reads its
        config on each frame). Removals are torn down before additions are
        started, so the worker set always reflects one consistent book.

        Removal is decided from raw config names, not ``load_strategies``
        success, so a transient import failure cannot silently disable a
        strategy.
        """
        new_entries: dict[str, dict[str, Any]] = {
            sc["name"]: sc
            for sc in new_config.get("strategies", [])
            if isinstance(sc, dict) and isinstance(sc.get("name"), str)
        }
        if not new_entries and new_config.get("strategies"):
            self.logger.error(
                "[ConfigSync] update contained no valid strategy entries "
                "\u2014 ignoring to avoid wiping running strategies."
            )
            return

        def _base_of(full_name: str) -> str:
            return full_name.rsplit("_", 1)[0]

        new_instances: dict[str, StrategyBase] = {
            s.name: s for s in load_strategies(new_config, self.clients, self.logger)
        }
        current: dict[str, StrategyBase] = {s.name: s for s in self.strategies}
        added = [name for name in new_instances if name not in current]

        # Two-tier removal (see historic behavior): dropped base name always
        # removes; a re-pointed client (base present, different instance name)
        # removes old + adds new; a transient import failure (base present, no
        # new instance) preserves the running one.
        new_instance_bases = {_base_of(n) for n in new_instances}
        removed = [
            name
            for name in current
            if _base_of(name) not in new_entries
            or (name not in new_instances and _base_of(name) in new_instance_bases)
        ]
        kept = [name for name in current if name not in removed]

        for name in removed:
            self._stop_worker(name)
            self.strategies[:] = [s for s in self.strategies if s.name != name]
            self.logger.info(f"[ConfigSync] {name}: removed.")

        for name in added:
            instance = new_instances[name]
            self.strategies.append(instance)
            self.logger.info(f"[ConfigSync] {name}: added.")

        for name in kept:
            strategy = current[name]
            entry = new_entries.get(_base_of(name))
            if entry is None or not hasattr(strategy, "config"):
                continue
            overrides = entry.get("config", {}) or {}
            if not overrides:
                continue
            applied: list[str] = []
            for k, v in overrides.items():
                if not hasattr(strategy.config, k):
                    self.logger.warning(
                        f"[ConfigSync] {strategy.name}: unknown key '{k}' \u2014 skipped."
                    )
                    continue
                try:
                    setattr(strategy.config, k, v)
                    applied.append(k)
                except Exception as e:
                    self.logger.error(
                        f"[ConfigSync] {strategy.name}: failed to set '{k}': {e}"
                    )
            if applied:
                self.logger.info(
                    f"[ConfigSync] {strategy.name}: applied {len(applied)} override(s): {applied}"
                )

        # Strategy basket may have changed — re-resolve venue bindings and start
        # workers for the new instances. A live stream is provisioned lazily by
        # the data source on the first read, so there is no basket to reconcile.
        self.venues, self.venue_for, self._strategies_by_venue = self._build_venues()
        for name in added:
            self._start_worker(name)

    # -------------------------------------------------------------------------
    # Workers — one task per strategy on the shared loop
    # -------------------------------------------------------------------------
    def _start_worker(self, name: str) -> None:
        """Start the strategy's run as one task on the shared loop.

        The task awaits ``strategy.run(venue, stop=stop_event)`` exactly once.
        A live ``fetch`` awaits the source's next settled bar, so the run lasts
        until its stop event is set: there is no restart between runs and
        nothing to poll. A task that ends on its own — its source ran out, the
        strategy raised — is reported loudly by ``_on_run_finished`` and left
        finished, because that is an operator-visible event the monitor plane
        must be able to see; restarting it silently would hide it.
        """
        worker = self._workers.get(name)
        if worker is not None and not worker.done():
            return
        venue = self.venue_for.get(name)
        strategy = next((s for s in self.strategies if s.name == name), None)
        if venue is None or strategy is None:
            self.logger.error(f"[{name}] cannot start worker: no venue/strategy")
            return
        # Wire the monitor emit hook into the strategy so its per-frame spans
        # reach the monitor plane — a strategy run without telemetry would be
        # an unmonitored divergence risk. A strategy without the slot still
        # runs; telemetry is the only thing lost.
        with contextlib.suppress(Exception):
            cast("Any", strategy)._monitor_emit = self._monitor_emit

        stop_event = threading.Event()
        loop = _ensure_loop()

        def _create_run_task() -> asyncio.Task[Any]:
            return loop.create_task(
                strategy.run(venue, stop=stop_event), name=f"strategy-{name}"
            )

        self._stops[name] = stop_event
        try:
            task = _call_on_loop(_create_run_task)
        except Exception:
            self._stops.pop(name, None)
            raise
        self._workers[name] = task
        task.add_done_callback(
            functools.partial(self._on_run_finished, name, stop_event)
        )
        self.logger.info(
            f"[{name}] worker started on venue {getattr(venue, 'id', venue)}"
        )

    def _on_run_finished(
        self, name: str, stop_event: threading.Event, task: asyncio.Task[Any]
    ) -> None:
        """Report a run that ended, and never start another one.

        A run ends either because its stop event was set — the routine case — or
        on its own: its source stopped delivering for good, or the strategy
        raised. The last two are divergence the operator must see, so they are
        logged loudly and the task is left finished: the monitor plane reads a
        stopped strategy rather than a silently revived one.
        """
        if task.cancelled():
            self.logger.info(f"[{name}] worker cancelled")
        elif (error := task.exception()) is not None:
            self.logger.error(f"[{name}] strategy run failed", exc_info=error)
        elif stop_event.is_set():
            self.logger.info(f"[{name}] worker stopped")
        else:
            self.logger.warning(
                f"[{name}] strategy run ended on its own (source exhausted or "
                "run returned) — not restarted; the monitor plane sees this "
                "strategy as stopped"
            )

    def _detach_worker(
        self, name: str
    ) -> tuple[threading.Event | None, asyncio.Task[Any] | None]:
        """Set the worker's stop event and drop its bookkeeping.

        Setting the event is the entire stop signal: ``run`` races it against
        every wait for the next frame, so the run ends at a frame boundary
        without a poll. Returning the task lets the caller wait for that end.
        """
        stop_event = self._stops.pop(name, None)
        task = self._workers.pop(name, None)
        if stop_event is not None:
            stop_event.set()
        return stop_event, task

    async def _await_stopped(self, name: str, task: asyncio.Task[Any]) -> None:
        """Wait (bounded) for an already-stopped run to end; warn if it will not.

        Bounded on purpose: a run that ignores its stop must leave a warning,
        not a hung shutdown. A run that failed is already reported by its own
        completion callback, so its exception is not raised again here.
        """
        if task.done():
            return
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=_STOP_WAIT_SECONDS)
        except TimeoutError:
            self.logger.warning(
                f"[{name}] worker did not stop within {_STOP_WAIT_SECONDS:g}s"
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            pass  # the run's own completion callback reported the failure

    def _stop_worker(self, name: str) -> None:
        """Signal a worker to stop and wait (bounded) for its task to end.

        The wait bridges the loop to a ``concurrent.futures.Future``: a caller
        on another thread can block on it while the loop runs the task to its
        end. A caller already on the loop cannot — the loop is what finishes
        the run, so blocking it would stall the very stop being waited for —
        and hands the same bounded wait to the loop as its own task instead, so
        a run that misses the bound is still reported.
        """
        _stop_event, task = self._detach_worker(name)
        if task is None or task.done():
            return
        loop = _ensure_loop()
        if _on_loop_thread():
            loop.create_task(self._await_stopped(name, task))
            return
        waiter = asyncio.run_coroutine_threadsafe(self._await_stopped(name, task), loop)
        try:
            # Twice the run's own bound: the inner wait reports a stuck run, so
            # reaching this outer bound means the loop itself is not running.
            waiter.result(timeout=_STOP_WAIT_SECONDS * 2)
        except concurrent.futures.TimeoutError:
            self.logger.warning(
                f"[{name}] worker stop did not complete within "
                f"{_STOP_WAIT_SECONDS * 2:g}s (strategy loop not responding)"
            )

    def _start_all_workers(self) -> None:
        for s in self.strategies:
            self._start_worker(s.name)

    def _stop_all_workers(self) -> None:
        for name in list(self._workers):
            self._stop_worker(name)

    def _poll_config_once(self) -> None:
        """Poll the config backend and apply one change synchronously."""
        try:
            new_cfg = self.config_sync.poll()
            if new_cfg is not None:
                self._apply_config_update(new_cfg)
        except Exception as e:
            self.logger.error(f"config poll failed: {e}")

    # -------------------------------------------------------------------------
    # Supervisor Loop (the config plane — no strategy heartbeat / tick)
    # -------------------------------------------------------------------------
    def run(self) -> None:
        """Boot every strategy run on the shared loop, then supervise config.

        Boot ensures the loop and starts each strategy's run as a task; a live
        stream is still provisioned by the data source on the run's first read,
        so nothing is declared up front. After that the supervisor only polls
        the runtime-config backend — the config plane, which never gates or
        ticks a strategy: bars reach each run by push from its own source, and
        each run owns its cadence and its monitor rows.
        """
        self.logger.info("Starting Unified Trader...")

        _ensure_loop()
        self._start_all_workers()

        try:
            while True:
                self._poll_config_once()
                self._stop.wait(timeout=30.0)
        except KeyboardInterrupt:
            self.logger.info("Stopping...")
        except Exception as e:
            self.logger.error(f"Supervisor loop error: {e}")
        finally:
            # Stop every run before the loop goes away: each stop event is set
            # and its task awaited (bounded) here, on the supervisor's thread.
            self._stop_all_workers()
            self._stop_streams()
            _stop_loop()

    @property
    def _stop(self) -> threading.Event:
        """Process-wide stop event (set on KeyboardInterrupt)."""
        event = getattr(self, "_stop_event", None)
        if event is None:
            event = threading.Event()
            self._stop_event = event
        return event


def main() -> None:
    """Bootstrap the live trader: configure logging, then run the loop.

    Logging setup and the atexit shutdown hook are owned by this entry point —
    importing ``quant.live.trader`` must not reconfigure logging or write
    ``trader.log`` into the current directory, so only the script entry runs
    them.
    """
    configured = setup_logging()
    atexit.register(cleanup)
    UnifiedTrader(logger=configured).run()


if __name__ == "__main__":  # pragma: no cover
    main()
