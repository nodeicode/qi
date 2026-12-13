#!/usr/bin/env python
"""
Unified Trader — thin venue orchestrator over the strategy-owned run loop.

Deploys self-contained modular strategies in a multi-threaded runner. Each
strategy declares a venue (``config.venue``); the trader resolves **one venue
per declared id** (the venue itself owns broker auth, data sourcing,
account/portfolio access, ordering, and its session) and drives each strategy
through its own ``StrategyBase.run`` — the strategy owns the whole decision
pipeline (fetch → session gate → decide → venue submission → decision record).
The trader holds no broker objects, data handlers, wallets, or session
trackers: the broker account via the venue's account access is the source of
truth for live state, and no local ``trader_state.json`` snapshot is read or
written.

Supported live strategy shape (parity with backtest):
    declares typed instruments and bars feeds (venue, symbol, datatype,
    cadence), and a venue, with a config carrying DATA_DELAY (backtest
    fill-clock delay in minutes, for parity with a delayed live feed) — then
    overrides the single author body decide(data, portfolio) that generates
    entries and evaluates the portfolio's open positions for exits. No internal
    data fetches inside the author body; data arrives via the strategy's own
    fetch at its declared cadence.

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
from typing import Any

from quant.config import ConfigSource, ConfigSync, EnvConfigSource, FileConfigSource
from quant.data.data_handler import AlpacaDataHandler

# -----------------------------------------------------------------------------
# Imports
# -----------------------------------------------------------------------------
from quant.live.protocols import LiveStrategyProtocol
from quant.live.strategy_loader import declared_feeds, load_strategies
from quant.live.utils import (
    resolve_env,
    set_tick_dispatch_ns,
    setup_logging,
    tick_dispatch_ns,
)
from quant.observability import Span, SpanName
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
    def __init__(self, *, logger: logging.Logger | None = None) -> None:
        self.logger = logger or logging.getLogger(__name__)

        # Build the runtime-config backend selected by configuration and wrap
        # it in the generic ConfigSync shell (a passive poller: no threads, no
        # callbacks; the main loop calls poll() each tick and applies any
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

        # The engine-as-orchestrator was deleted: each strategy owns its own
        # decision pipeline via ``StrategyBase.run`` (the trader supplies the
        # venue + delivery stamps on the tick). ``self.engines`` is retained
        # as an empty per-strategy registry so the warm-up / dispatch helpers
        # iterate harmlessly under the upcoming supervisor rebuild; it holds no
        # engine objects because there are no engines left to hold.
        self.engines: dict[str, Any] = {}

        # RLock guards shared state accessed from process_strategy worker threads.
        self.lock = threading.RLock()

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
        Engines are keyed by strategy name and stay put; only venue bindings are
        reassigned. Venue-owned portfolios are re-derived on the next account
        refresh.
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
    # Live Config Updates
    # -------------------------------------------------------------------------
    def _apply_config_update(self, new_config: dict[str, Any]) -> None:
        """Reconcile running strategies against an SSM config update.

        Called from the main loop only, between strategy fan-outs — no lock
        needed as no worker threads are active at this point. **Added** — new
        base name: fresh instance + venue binding. **Removed** — base
        name gone from config: instance dropped (positions stay on the broker,
        the source of truth). **Changed** — overrides applied in-place.
        Added/removed strategies self-drive via their own ``StrategyBase.run``;
        the trader re-resolves venue bindings for the new basket.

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

        # Strategy basket may have changed — re-resolve venue bindings and keep
        # the live bar-stream subscription aligned per venue data source.
        self.venues, self.venue_for, self._strategies_by_venue = self._build_venues()
        try:
            self._reconcile_streams()
        except Exception as e:  # pragma: no cover - defensive
            self.logger.warning(f"[ConfigSync] bar stream reconcile failed: {e}")

    # -------------------------------------------------------------------------
    # Data & Strategy Execution
    # -------------------------------------------------------------------------
    def process_strategy(
        self, strategy: LiveStrategyProtocol, now: datetime.datetime
    ) -> None:
        """Drive one due run of *strategy* at *now* through its venue.

        The strategy owns the whole decision path: ``StrategyBase.run`` for a
        single delivery stamp runs ``fetch`` (publishing the settled frames at
        the strategy's cadence), then the session gate, the author body
        ``decide``, venue order submission, and the decision record.
        ``asyncio.run`` starts a fresh event loop for this worker so the
        strategy's pub/sub queue runs without sharing a loop across the pool's
        threads. ``now`` is canonicalised to tz-naive UTC (the venue boundary
        contract). Exceptions are caught here so one broken strategy cannot
        prevent others in a tick; the per-future try/except in ``run`` is a
        secondary safety net.
        """
        now = to_utc_naive(now)
        try:
            asyncio.run(strategy.run(self.venue_for[strategy.name], [now]))
        except Exception as e:
            self.logger.exception(
                f"[{getattr(strategy, 'name', '?')}] Unhandled error in strategy runner: {e}"
            )

    def _process_strategy_timed(
        self, strategy: LiveStrategyProtocol, now: datetime.datetime, submit_ns: int
    ) -> None:
        """Worker entrypoint that measures dispatch jitter.

        ``submit_ns`` is captured by the caller at ``pool.submit`` time; the
        elapsed wall time until this worker actually starts is published via the
        ``tick_dispatch_ns`` contextvar, which the strategy-run monitor events
        pick up without any trader↔core coupling.
        """
        dispatch_ns = time.perf_counter_ns() - submit_ns
        prev = tick_dispatch_ns()
        set_tick_dispatch_ns(dispatch_ns)
        try:
            self.process_strategy(strategy, now)
        finally:
            set_tick_dispatch_ns(prev)

    # -------------------------------------------------------------------------
    # Main Loop
    # -------------------------------------------------------------------------
    def _dispatch_strategies(
        self,
        strategies: list,
        now: datetime.datetime,
        pool: concurrent.futures.ThreadPoolExecutor,
    ) -> None:
        """Submit *strategies* to the pool and await each future.

        One pool for the process lifetime (created in ``run``); runtime-added
        strategies queue. The submit timestamp lets each worker measure
        dispatch jitter (loop → pool → worker start).
        """
        if not strategies:
            return
        futures = {
            pool.submit(self._process_strategy_timed, s, now, time.perf_counter_ns()): s
            for s in strategies
        }
        for future in concurrent.futures.as_completed(futures):
            strategy = futures[future]
            try:
                future.result()
            except Exception as e:
                self.logger.exception(
                    f"[{strategy.name}] Unhandled error in strategy runner: {e}"
                )

    def _warm_up_all(self, now: datetime.datetime) -> bool:
        """Best-effort, strategy-agnostic backfill for every running strategy.

        The old per-engine warm-up went away with the engine; strategies now
        warm through their own ``StrategyBase`` backfill/data entry against
        the venue's data source. This method is retained as a no-op hook (the
        per-strategy backfill spawn lives with the loop supervisor rebuild) and
        reports ``warmed=False`` until that wiring lands. Off the decision-path
        SLOs; the monitor tracks warm-up as its own non-SLO series
        (``kind: warmup``).
        """
        per_strategy_ns: dict[str, int] = {}
        event: dict[str, Any] = {"kind": "warmup", "warmed": False}
        warmed = False
        with Span(SpanName.WARMUP_TOTAL, emit=self._monitor_emit, event=event):
            for s_name, engine in self.engines.items():
                try:
                    _ts = time.perf_counter_ns()
                    if engine.warmup(now, self.venue_for[s_name]):
                        warmed = True
                    per_strategy_ns[str(s_name)] = time.perf_counter_ns() - _ts
                except Exception:
                    # Warm-up is best-effort — a failure just means the first
                    # tick runs cold (the normal pre-warm behavior).
                    self.logger.exception(f"[{s_name}] warm-up failed, will run cold")
        event["warmed"] = warmed
        return warmed

    def run(self) -> None:
        self.logger.info("Starting Unified Trader...")

        # Start the live delayed-SIP minute-bar fills FIRST so bars bank in the
        # in-memory store while warm-up runs; then warm-up before the loop.
        try:
            self._reconcile_streams()
        except Exception as e:  # pragma: no cover - defensive
            self.logger.warning("bar stream failed to start: %s", e)
        try:
            self._warm_up_all(datetime.datetime.now(datetime.UTC))
        except Exception as e:  # pragma: no cover - defensive
            self.logger.exception(f"startup warm-up failed: {e}")

        # One strategy pool for the process lifetime (thread spawn per minute
        # was pure churn); sized generously so runtime-added strategies queue
        # rather than spawn new threads. Shut down on exit.
        pool = concurrent.futures.ThreadPoolExecutor(
            max_workers=max(4, len(self.strategies) * 2)
        )
        try:
            self._main_loop(pool)
        finally:
            self._stop_streams()
            pool.shutdown(wait=True)

    def _main_loop(self, pool: concurrent.futures.ThreadPoolExecutor) -> None:
        last_loop_start: datetime.datetime | None = None
        while True:
            try:
                now = datetime.datetime.now(datetime.UTC)
                # Main-loop cycle drift vs the nominal 60 s cadence (sleep
                # drift + config-poll contention), published on the heartbeat.
                main_loop_lag_ns = 0
                if last_loop_start is not None:
                    main_loop_lag_ns = (
                        int((now - last_loop_start).total_seconds() * 1e9)
                        - 60_000_000_000
                    )
                last_loop_start = now

                # Gate per venue on its own session, refresh its account access
                # (off the author-body path), and dispatch its strategies.
                any_open = False
                for vid, group in self._strategies_by_venue.items():
                    venue = self.venues.get(vid)
                    if venue is None:
                        continue
                    open_now = callable(
                        getattr(venue, "is_open_at", None)
                    ) and venue.is_open_at(now)
                    if not open_now:
                        continue
                    any_open = True
                    reconstruct = getattr(venue, "reconstruct_portfolio", None)
                    if callable(reconstruct):
                        try:
                            reconstruct(now=now)
                        except Exception as e:
                            self.logger.warning(
                                "account refresh failed for %s: %s", vid, e
                            )
                    self._dispatch_strategies(group, now, pool)

                if not any_open:
                    self.logger.info("Market closed. Waiting...")
                    time.sleep(60)
                    continue

                # Poll the config backend once per tick (lightweight — only
                # parses the payload when the backend version changes).
                new_cfg = self.config_sync.poll()
                if new_cfg is not None:
                    self._apply_config_update(new_cfg)

                if self._monitor_enabled:
                    try:
                        from quant.live.monitor.emit import (  # noqa: PLC0415
                            emit as monitor_emit,  # defers the quant[otel] extra
                        )

                        monitor_emit(
                            {"kind": "heartbeat", "main_loop_lag_ns": main_loop_lag_ns}
                        )
                    except Exception:
                        # A monitor failure must never halt the tick loop.
                        pass

                # Sleep until next minute starts to prevent drift.
                now_local = datetime.datetime.now()
                next_minute = (now_local + datetime.timedelta(minutes=1)).replace(
                    second=0, microsecond=0
                )
                sleep_seconds = (next_minute - now_local).total_seconds()
                time.sleep(max(0.1, sleep_seconds))

            except KeyboardInterrupt:
                self.logger.info("Stopping...")
                self._stop_streams()
                break
            except Exception as e:
                self.logger.error(f"Main loop error: {e}")
                time.sleep(60)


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
