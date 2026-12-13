#!/usr/bin/env python
"""
Unified Trader — thin multi-threaded supervisor of self-driving strategy loops.

Deploys self-contained modular strategies in a multi-threaded runner. Each
strategy declares a venue (``config.venue``); the trader resolves **one venue
per declared id** (the venue itself owns broker auth, data sourcing,
account/portfolio access, ordering, and its session). The trader then spawns
one self-driving loop per strategy — each runs ``StrategyBase.run`` — and is
nothing more than a supervisor over those loops: it starts/stops them, adds
and removes them on config updates (warm-starting added/restarted loops via
``backfill``), fans them across a ``ThreadPoolExecutor``, and shares only
bounded per-feed stores. The trader holds no engines, drives no shared
per-minute heartbeat, fetches no data for strategies, and submits no orders:
final order execution is the venue's execution client, reached by each
strategy's own ``run``.

The venue is the single seam that differs between live and backtest; the same
``StrategyBase.run`` drives both, so live behavior is a truthful preview of
the backtest path. The broker account via the venue's account access is the
source of truth for live state, and no local ``trader_state.json`` snapshot is
read or written.

Reference strategy: example_equity (1h bars feed).

Usage:
    python trader.py
"""

import asyncio
import atexit
import concurrent.futures
import datetime
import logging
import os
import threading
import time
from typing import Any, cast

import pandas as pd

from quant.config import ConfigSource, ConfigSync, EnvConfigSource, FileConfigSource
from quant.data.data_handler import AlpacaDataHandler

# -----------------------------------------------------------------------------
# Imports
# -----------------------------------------------------------------------------
from quant.live.protocols import LiveStrategyProtocol
from quant.live.strategy_loader import declared_feeds, load_strategies
from quant.live.utils import resolve_env, setup_logging
from quant.utils.time import closed_bar_asof
from quant.venue import AlpacaVenue, venue_by_name
from quant.venue.base import to_utc_naive

# -----------------------------------------------------------------------------
# Logging Setup
# -----------------------------------------------------------------------------
logger = logging.getLogger(__name__)


def cleanup():
    logger.info("Shutting down trader...")
    logging.shutdown()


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

    ``alpaca`` builds the self-contained ``AlpacaVenue`` (owns auth, data,
    account, ordering, session); any other registered live venue is constructed
    with the same kwargs so an unknown/unsupported id fails loudly. Only called
    for a venue id with no existing instance (boot, or a config update that
    introduces a brand-new venue).
    """
    log = logger or logging.getLogger(__name__)
    try:
        if vid == "alpaca":
            # The live data source is built here (per venue) and handed to the
            # venue so it owns data sourcing; construction needs live
            # credentials, which this boot path expects.
            return AlpacaVenue(
                strategies=group,
                clients=clients,
                data_source=AlpacaDataHandler(clients=clients),
                logger=log,
            )
        return venue_by_name(vid, strategies=group, clients=clients, logger=log)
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
    """Return the runtime-config backend name from the environment.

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
# Unified Trader — thin supervisor of per-strategy run loops
# -----------------------------------------------------------------------------
class UnifiedTrader:
    def __init__(self, *, logger: logging.Logger | None = None) -> None:
        self.logger = logger or logging.getLogger(__name__)

        # Build the runtime-config backend selected by configuration and wrap
        # it in the generic ConfigSync shell (a passive poller: no threads, no
        # callbacks; a supervisor config-watcher polls it periodically).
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

        # Load strategies (validating client keys against the ledger) and
        # resolve one venue per declared venue id. ``raise_on_empty`` makes a
        # config that declared strategies but loaded none fail loudly at boot.
        self.strategies = load_strategies(
            self.config, self.clients, self.logger, raise_on_empty=True
        )
        self.venues, self.venue_for, self._strategies_by_venue = self._build_venues()

        # Optional monitor emit hook (signal drift + latency telemetry). On by
        # default; MONITOR=0 to opt out. quant never imports quant.live.monitor
        # above this wiring point; when the otel extra is absent emit is a
        # no-op and we log how to enable it.
        self._monitor_emit = None
        self._monitor_enabled = os.environ.get("MONITOR", "1") == "1"
        if self._monitor_enabled:
            from quant.live.monitor.emit import (  # noqa: PLC0415  # defers the quant[otel] extra
                emit as monitor_emit,
            )
            from quant.live.monitor.emit import (  # noqa: PLC0415  # defers the quant[otel] extra
                enabled as monitor_enabled,
            )

            self._monitor_emit = monitor_emit
            if not monitor_enabled():
                self.logger.warning(
                    "[MONITOR] OpenTelemetry not installed; telemetry is a "
                    "no-op. Install `quant[otel]` to enable end-to-end monitoring."
                )
        else:
            self.logger.info("[MONITOR] disabled (set MONITOR=1 to enable)")

        # The loader constructs strategies before this trader's emit hook
        # exists, so stamp the live hook onto each loaded strategy now (and
        # on every later reload) or their run spans would never emit.
        for s in self.strategies:
            self._stamp_monitor_emit(s)

        # Loop-supervisor state. The trader holds NO engines; each strategy is
        # a self-driving ``StrategyBase.run`` loop with its own queue + cursor
        # (never shared across threads). ``_loops`` maps strategy name → the
        # pool Future running its loop (``None`` until the pool is started);
        # ``_stop_flags`` maps name → an Event with which the supervisor stops
        # that loop; ``_strategy_versions`` bumps on each loop (re)start so a
        # config change invalidates a warm-started loop's backfilled spans.
        self._loops: dict[str, Any] = {}
        self._stop_flags: dict[str, threading.Event] = {}
        self._strategy_versions: dict[str, int] = {}
        self._loop_lock = threading.RLock()

        # Populated once ``start()`` runs; a ``None`` pool means the supervisor
        # is not running (boot/config updates still bookkeep loops correctly).
        self._pool: concurrent.futures.ThreadPoolExecutor | None = None
        self._watcher_stop: threading.Event | None = None

        # Tuning knobs: delivery-stamp cycle (live cadence granularity) and the
        # config-watcher poll interval (config updates are applied lazily).
        self._loop_cycle_seconds = float(os.environ.get("QI_LOOP_CYCLE_SEC", "1.0"))
        self._config_poll_seconds = float(os.environ.get("QI_CONFIG_POLL_SEC", "60"))
        self._loop_stop_timeout = float(os.environ.get("QI_LOOP_STOP_TIMEOUT", "30"))

        # Register one loop per loaded strategy (spawned when ``start()`` runs
        # and the pool is alive; ``_start_loop`` bookkeeps intent until then).
        for s in self.strategies:
            self._start_loop(s)

        self.logger.info("Trading Clients loaded: %s", list(self.clients.keys()))

    # -------------------------------------------------------------------------
    # Venue construction helpers
    # -------------------------------------------------------------------------
    def _build_venues(self):
        """(re)resolve venues/venue_for/groupings from the current strategy set.

        Called at boot (all venues new) and again after a config update. An
        already-built venue id is **reused** (same data source + execution
        client, so a config update never reopens credentials or rebuilds handler
        state); only genuinely new venue ids are constructed. Each reused venue's
        execution-client strategy basket is resynced to the now-current group.
        Loops keep running; only venue bindings are reassigned on a config
        update, and loop add/remove is handled by ``_apply_config_update``.
        """
        # Existing venues are retained (even when a group is briefly empty) so
        # a later config update that re-introduces the id reuses the venue's
        # data source + execution client instead of re-opening credentials.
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
            basket = getattr(
                getattr(venue, "execution_client", None), "_strategies", None
            )
            if basket is not None:
                basket[:] = list(group)
        venue_for: dict[str, Any] = {
            s.name: venues[_strategy_venue_id(s)] for s in self.strategies
        }
        return venues, venue_for, grouped

    def _venue_feeds(self, venue) -> list:
        """Union of feeds for the strategies served by *venue*."""
        return [
            feed
            for s in self.strategies
            if _strategy_venue_id(s) == getattr(venue, "id", venue)
            for feed in declared_feeds(s)
        ]

    def _reconcile_streams(self) -> None:
        """Reconcile bar streams once per distinct venue data source."""
        for venue in self.venues.values():
            source = getattr(venue, "data_source", None)
            reconcile = getattr(source, "reconcile_streams", None)
            if not callable(reconcile):
                continue
            try:
                reconcile(feeds=self._venue_feeds(venue))
            except Exception as e:  # pragma: no cover - defensive
                self.logger.warning(
                    "bar stream reconcile failed for %s: %s", venue.id, e
                )

    def _stop_streams(self) -> None:
        """Stop live streams on every venue data source."""
        for venue in self.venues.values():
            stop = getattr(getattr(venue, "data_source", None), "stop_streams", None)
            if callable(stop):
                try:
                    stop()
                except Exception as e:  # pragma: no cover - defensive
                    self.logger.warning("stream stop failed for %s: %s", venue.id, e)

    # -------------------------------------------------------------------------
    # Loop supervision
    # -------------------------------------------------------------------------
    def _loop_running(self, name: str) -> bool:
        """True when *name* has a live loop (bookkept or running in a pool)."""
        return name in self._stop_flags

    def _start_loop(self, strategy: LiveStrategyProtocol) -> None:
        """Register and (when the pool is live) spawn *strategy*'s loop.

        Warms the strategy's feeds via ``backfill`` before the loop starts so
        the first due run serves from the backfilled store. The strategy's own
        queue + cursor are per-strategy, so no mutable cursor or stream is
        shared across threads. When the supervisor is not started this only
        bookkeeps the loop (''intent'' — ``start()`` later spawns it).
        """
        # Every strategy entering the supervisor carries the trader's emit
        # hook (a fresh instance from a config reload was built with
        # ``_monitor_emit=None``), so its run spans emit in live.
        self._stamp_monitor_emit(strategy)
        with self._loop_lock:
            name = strategy.name
            venue = self.venue_for.get(name)
            if venue is None:
                self.logger.error("[%s] no venue bound; cannot start loop", name)
                return
            stop = self._stop_flags.get(name) or threading.Event()
            self._stop_flags[name] = stop
            self._strategy_versions[name] = self._strategy_versions.get(name, 0) + 1
            self.logger.info(
                "[%s] loop version %d", name, self._strategy_versions[name]
            )
            if self._pool is not None:
                try:
                    backfill = getattr(strategy, "backfill", None)
                    if callable(backfill):
                        backfill(venue)
                except Exception:  # pragma: no cover - defensive
                    self.logger.exception("[%s] backfill failed; will run cold", name)
                future = self._pool.submit(self._loop_worker, strategy, venue, stop)
                self._loops[name] = future
                self.logger.info("[%s] loop started", name)
            else:
                # Supervisor not running: record the loop intent only.
                self._loops[name] = None
                self.logger.info("[%s] loop registered (supervisor not started)", name)

    def _stop_loop(self, name: str) -> None:
        """Stop *name*'s loop: set its stop Event, await the worker, drop state.

        Only this strategy's loop is stopped; unrelated loops are untouched, so
        a config update removing one strategy never restarts its peers.
        """
        with self._loop_lock:
            stop = self._stop_flags.pop(name, None)
            if stop is not None:
                stop.set()
            future = self._loops.pop(name, None)
            if future is not None:
                try:
                    future.result(timeout=self._loop_stop_timeout)
                except Exception:  # pragma: no cover - defensive
                    self.logger.exception("[%s] loop stop timed out or errored", name)
            # ``_strategy_versions`` is left untouched here so a ``_restart_loop``
            # (config-change invalidation) bumps the generation counter; a removed
            # strategy's version is dropped explicitly by ``_apply_config_update``.
            self.logger.info("[%s] loop stopped", name)

    def _restart_loop(self, name: str, strategy: LiveStrategyProtocol) -> None:
        """Stop then re-start one strategy's loop (config-change invalidation).

        A kept strategy whose overrides changed must drop its warm-started
        backfilled spans and re-warm under the new config, so its loop is
        stopped, backfilled fresh, and restarted — leaving peers untouched.
        """
        self._stop_loop(name)
        self._start_loop(strategy)

    def _loop_worker(
        self,
        strategy: LiveStrategyProtocol,
        venue: Any,
        stop: threading.Event,
    ) -> None:
        """One self-driving strategy loop: ``StrategyBase.run`` until *stop*.

        ``run`` owns the whole decision path — on each delivery stamp it calls
        the strategy's ``fetch`` (its cadence/data entry), then drains the
        published frames through the venue-session gate, the author body
        ``decide``, venue order submission, and the decision record. The venue
        is the strategy's execution authority; no cursor or mutable stream is
        shared across worker threads. A crash is logged loudly and the loop
        exits (the supervisor records the gone loop).
        """
        try:
            # The strategy's inherited run is an async coroutine; awaiting it here
            # drives the whole decision path until the loop's stop event is set.
            asyncio.run(strategy.run(venue, self._live_stamps(strategy, venue, stop)))
        except Exception:  # pragma: no cover - defensive
            self.logger.exception("[%s] strategy loop crashed", strategy.name)
        finally:
            self.logger.info("[%s] strategy loop exited", strategy.name)

    async def _live_stamps(self, strategy, venue, stop: threading.Event):
        """Endless async iterable of delivery stamps until *stop* is set.

        Yields a fresh naive-UTC clock each cycle so the strategy's own fetch
        can advance its cadence; emits ONE heartbeat for the current strategy
        each cycle; then paces with a bounded sleep. The async generator
        proxy-wraps so ``StrategyBase.run`` consumes a live clock stream, and
        returning when *stop* is set lets a worker wind down promptly.
        """
        while not stop.is_set():
            now = datetime.datetime.now(datetime.UTC)
            yield now
            self._monitor_heartbeat(strategy, now)
            await asyncio.sleep(self._loop_cycle_seconds)

    # -------------------------------------------------------------------------
    # Monitor wiring — emit-hook stamping + strategy-set cadence-lag / store-
    # bounds series.
    # -------------------------------------------------------------------------
    def _stamp_monitor_emit(self, strategy: LiveStrategyProtocol) -> None:
        """Stamp *strategy*'s telemetry hook with the trader's emit function.

        The strategy loader builds instances before this trader resolves its
        optional emit hook, so a loaded strategy enters the book with
        ``_monitor_emit=None`` and its run spans (FETCH/DECIDE/
        DECISION_SUBMIT/WARMUP_TOTAL) would never emit. This runs at boot,
        after config-update reloads, and at every loop start so each loaded
        instance shares the trader's hook; stamping ``None`` (telemetry
        disabled or the otel extra absent) clears the hook so spans then emit
        nothing. Strategies without the ``_monitor_emit`` attribute (plain
        test doubles) are left untouched.
        """
        if hasattr(strategy, "_monitor_emit"):
            # The hook is not on the typed protocol surface; stamp it on the
            # live instance directly (``Any`` sidesteps the protocol typing).
            cast("Any", strategy)._monitor_emit = self._monitor_emit

    def _monitor_heartbeat(self, strategy: LiveStrategyProtocol, now=None) -> None:
        """Emit ONE cadence-lag + store-bounds heartbeat for *strategy* at
        *now* — the strategy owning the current loop cycle.

        Each live loop cycle emits a single heartbeat for its own strategy
        (never one per loaded strategy per cycle, which would inflate the
        series by the number of running strategies). The series shows which
        strategy is starved or stale rather than a global wall-clock pace.
        Emits nothing when the monitor hook is absent.
        """
        if self._monitor_emit is None:
            return
        venue = self.venue_for.get(strategy.name)
        if venue is None:
            return
        now_ts = pd.Timestamp(to_utc_naive(now or datetime.datetime.now(datetime.UTC)))
        self._monitor_emit(
            {
                "kind": "heartbeat",
                "strategy": strategy.name,
                "cadence_lag_ns": self._cadence_lag_ns(strategy, now_ts),
                "store_bounds_ns": self._store_bounds_ns(strategy, venue),
            }
        )

    def _cadence_lag_ns(self, strategy, now: pd.Timestamp) -> int:
        """Nanoseconds since the newest closed bar of *strategy*'s feeds at
        *now* (0 when it declares no feeds or has none due yet)."""
        if not getattr(strategy, "feeds", None):
            return 0
        newest = max(closed_bar_asof(now, f.cadence) for f in strategy.feeds)
        return int(max(0, (now - newest).total_seconds()) * 1_000_000_000)

    def _store_bounds_ns(self, strategy, venue) -> int:
        """Age (ns) of the venue's oldest per-feed store bar for *strategy*'s
        feeds; 0 when the venue exposes no store-bounds surface (unknown)."""
        source = getattr(venue, "data_source", None)
        bounds = getattr(source, "store_bounds", None)
        if callable(bounds):
            try:
                return int(bounds())
            except Exception:  # pragma: no cover - defensive
                pass
        return 0

    # -------------------------------------------------------------------------
    # Live config updates — loop lifecycle + backfill invalidation
    # -------------------------------------------------------------------------
    def _apply_config_update(self, new_config: dict[str, Any]) -> None:
        """Reconcile running strategies against a config update.

        **Added** — new base name: fresh instance + loop started (+ venue
        binding). **Removed** — base name gone: instance + loop dropped
        (positions stay on the broker, the source of truth). **Changed** —
        overrides applied in-place and that strategy's loop restarted so the
        new config's warm start is backfilled fresh (invalidation).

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

        new_instances: dict[str, LiveStrategyProtocol] = {
            s.name: s for s in load_strategies(new_config, self.clients, self.logger)
        }
        current: dict[str, LiveStrategyProtocol] = {s.name: s for s in self.strategies}
        added = [name for name in new_instances if name not in current]

        # Two-tier removal: dropped base name always removes; a re-pointed
        # client (base present, different instance name) removes old + adds new;
        # a transient import failure (base present, no new instance) preserves
        # the running one.
        new_instance_bases = {_base_of(n) for n in new_instances}
        removed = [
            name
            for name in current
            if _base_of(name) not in new_entries
            or (name not in new_instances and _base_of(name) in new_instance_bases)
        ]
        kept = [name for name in current if name not in removed]

        # Removed — drop the instance and its loop bookkeeping (peers untouched).
        for name in removed:
            self.strategies[:] = [s for s in self.strategies if s.name != name]
            self.logger.info(f"[ConfigSync] {name}: removed.")
            self._stop_loop(name)
            self._strategy_versions.pop(name, None)

        # Added — hold the fresh instance on the basket; its loop starts after
        # venues are re-resolved (the loop needs its venue binding).
        for name in added:
            self.strategies.append(new_instances[name])
            self.logger.info(f"[ConfigSync] {name}: added.")

        # Changed — apply overrides in place; a strategy whose config changed
        # needs its backfilled spans invalidated (loop restarted, re-warmed).
        changed_strategies: list[LiveStrategyProtocol] = []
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
                        f"[ConfigSync] {strategy.name}: unknown key '{k}' "
                        "\u2014 skipped."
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
                    f"[ConfigSync] {strategy.name}: applied "
                    f"{len(applied)} override(s): {applied}"
                )
                changed_strategies.append(strategy)

        # Freshly constructed and kept strategies must all carry the trader's
        # emit hook (the reload's new instances were built with
        # ``_monitor_emit=None``); stamp before their loops (re)start so spans
        # keep emitting after a config update. This also re-stamps any strategy
        # whose loop was removed and later re-added.
        for s in self.strategies:
            self._stamp_monitor_emit(s)

        # Strategy basket changed — re-resolve venue bindings and keep the live
        # bar-stream subscription aligned per venue data source.
        self.venues, self.venue_for, self._strategies_by_venue = self._build_venues()
        try:
            self._reconcile_streams()
        except Exception as e:  # pragma: no cover - defensive
            self.logger.warning(f"[ConfigSync] bar stream reconcile failed: {e}")

        # Start loops for added strategies and restart changed ones (invalidate
        # backfill) now that venues are re-resolved.
        for name in added:
            self._start_loop(new_instances[name])
        for strategy in changed_strategies:
            self._restart_loop(strategy.name, strategy)

    # -------------------------------------------------------------------------
    # Top-level lifecycle
    # -------------------------------------------------------------------------
    def start(self) -> None:
        """Start the supervisor: reconcile streams, spawn one loop per strategy,
        and begin watching the config backend for updates."""
        self.logger.info("Starting Unified Trader...")
        try:
            self._reconcile_streams()
        except Exception as e:  # pragma: no cover - defensive
            self.logger.warning("bar stream failed to start: %s", e)

        # One pool for the process lifetime; loops queue rather than spawn new
        # threads on config updates. Each loop is one synchronous deterministic
        # unit (a strategy), sharing only bounded per-feed stores — no shared
        # cursor or mutable stream across threads.
        self._pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(4, len(self.strategies) * 2),
            thread_name_prefix="strategy-loop",
        )
        self._watcher_stop = threading.Event()
        for s in self.strategies:
            self._start_loop(s)

        # A lightweight config watcher applies runtime updates so loops can be
        # added/removed without a shared heartbeat or dispatch fan-out.
        if self._config_poll_seconds > 0:
            self._pool.submit(self._config_watcher, self._watcher_stop)

    def _config_watcher(self, stop: threading.Event) -> None:
        """Poll the config backend and apply updates until *stop* is set."""
        while not stop.is_set():
            try:
                new_cfg = self.config_sync.poll()
                if new_cfg is not None:
                    self._apply_config_update(new_cfg)
            except Exception:  # pragma: no cover - defensive
                self.logger.exception("config poll failed")
            stop.wait(self._config_poll_seconds)

    def stop(self) -> None:
        """Stop every loop, the config watcher, and the pool; stop streams."""
        self.logger.info("Stopping Unified Trader...")
        for name in list(self._loops):
            self._stop_loop(name)
        if self._watcher_stop is not None:
            self._watcher_stop.set()
        if self._pool is not None:
            self._pool.shutdown(wait=True)
            self._pool = None
        self._stop_streams()

    def run(self) -> None:
        """Blocking entrypoint: start the supervisor and run until interrupted."""
        self.start()
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            self.logger.info("Stopping (interrupt)...")
        finally:
            self.stop()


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
