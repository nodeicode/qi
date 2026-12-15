#!/usr/bin/env python
"""
Unified Trader — thin venue orchestrator over per-strategy runs.

Deploys self-contained modular strategies in a multi-threaded runner. Each
strategy declares a venue (``config.venue``); the trader resolves **one venue
per declared id** (the venue itself owns broker auth, data sourcing,
account/portfolio access, ordering, and its session) and runs each strategy
through it: one worker thread per strategy calls
``asyncio.run(strategy.run(venue, stop=stop_event))`` — the strategy's own
``fetch`` loop drives its decisions, no shared heartbeat or engine tick.
The trader holds no broker objects, data handlers, wallets, or session
trackers: the broker account via the venue's account access is the source of
truth for live state, and no local ``trader_state.json`` snapshot is read or
written.

Supported live strategy shape (parity with backtest):
    declares typed instruments and a venue, with a config carrying DATA_DELAY
    (backtest fill-clock delay in minutes, for parity with a delayed live
    feed) — then implements ``fetch`` (an async generator pulling data
    through the venue and yielding one ``Delivered`` frame per decision) and
    the single author body ``decide(data, portfolio)`` that generates entries
    and evaluates the portfolio's open positions for exits. No internal data
    fetches inside the author body; data arrives on the strategy's own
    fetch schedule.

Reference strategy: example_equity (1h bar subscription).

Usage:
    python trader.py
"""

import asyncio
import atexit
import contextlib
import logging
import os
import threading
from typing import Any, cast

from quant.config import ConfigSource, ConfigSync, EnvConfigSource, FileConfigSource
from quant.core import StrategyBase
from quant.data.data_handler import AlpacaDataHandler

# -----------------------------------------------------------------------------
# Imports
# -----------------------------------------------------------------------------
from quant.live.strategy_loader import declared_subscriptions, load_strategies
from quant.live.utils import resolve_env, setup_logging
from quant.venue import AlpacaVenue, venue_by_name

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
                # The handler duck-conforms to the subscription-keyed
                # ``get_data`` surface the venue wraps; the full protocol
                # (with the optional settle ``subscribe`` seam) is matched
                # structurally, so the assignment is narrowed explicitly.
                data_source=AlpacaDataHandler(clients=clients),
                logger=log,
            )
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
                # Log records ride the same extra: bridge the trader's own
                # logger and the strategies' parent logger so every ``logger.*``
                # line ships to OpenTelemetry logs in real time, and the
                # per-frame ``decision`` records the emit hook routes over land
                # in the same lane. The bridge is additive — the console/file
                # handlers keep running untouched.
                from quant.live.monitor.logs import (  # noqa: PLC0415  # defers the quant[otel] extra
                    install as install_log_bridge,
                )

                if not install_log_bridge(
                    self.logger, logging.getLogger(StrategyBase.__module__)
                ):
                    self.logger.warning(
                        "[MONITOR] log bridge unavailable; log records stay "
                        "local. Install `quant[otel]` to ship them to "
                        "OpenTelemetry."
                    )
        else:
            self.logger.info("[MONITOR] disabled (set MONITOR=1 to enable)")

        # One worker thread per strategy (started in ``run``): each calls
        # ``asyncio.run(strategy.run(venue, stop=stop_event))`` — the strategy
        # drives itself; there is no shared engine or tick loop. ``_stops``
        # holds the per-worker stop events; ``_workers`` the live threads.
        self._stops: dict[str, threading.Event] = {}
        self._workers: dict[str, threading.Thread] = {}

        self.logger.info("Trading Clients loaded: %s", list(self.clients.keys()))

    # -------------------------------------------------------------------------
    # Venue construction helpers
    # -------------------------------------------------------------------------
    def _build_venues(self):
        """(re)resolve venues/venue_for/groupings from the current strategy set.

        Called at boot (all venues new) and again after a config update. An
        already-built venue id is **reused** (same data source + execution
        client, so a config update never reopens credentials or rebuilds handler
        state); only genuinely new venue ids are constructed. Each reused
        venue's execution-client strategy basket is resynced to the now-current
        group. Only venue bindings are reassigned; venue-owned portfolios are
        re-derived on the next account refresh.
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

    def _venue_subscriptions(self, venue) -> list:
        """Union of subscriptions for the strategies served by *venue*."""
        return [
            sub
            for s in self.strategies
            if _strategy_venue_id(s) == getattr(venue, "id", venue)
            for sub in declared_subscriptions(s)
        ]

    def _reconcile_streams(self) -> None:
        """Reconcile bar streams once per distinct venue data source."""
        for venue in self.venues.values():
            source = getattr(venue, "data_source", None)
            reconcile = getattr(source, "reconcile_streams", None)
            if not callable(reconcile):
                continue
            try:
                reconcile(subscriptions=self._venue_subscriptions(venue))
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
        """Reconcile running strategies against a config update.

        Called from the supervisor loop only, between strategy worker changes —
        no worker is started/stopped while another worker is being mutated.
        **Added** — new base name: fresh instance + worker + venue binding.
        **Removed** — base name gone from config: worker stopped, instance
        dropped (positions stay on the broker, the source of truth).
        **Changed** — overrides applied in-place (the live instance reads its
        config on each frame).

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

        # Strategy basket may have changed — re-resolve venue bindings, start
        # workers for the new instances, and keep the live bar-stream
        # subscription aligned per venue data source.
        self.venues, self.venue_for, self._strategies_by_venue = self._build_venues()
        for name in added:
            self._start_worker(name)
        try:
            self._reconcile_streams()
        except Exception as e:  # pragma: no cover - defensive
            self.logger.warning(f"[ConfigSync] bar stream reconcile failed: {e}")

    # -------------------------------------------------------------------------
    # Worker threads — one asyncio.run(strategy.run(venue, stop)) per strategy
    # -------------------------------------------------------------------------
    def _start_worker(self, name: str) -> None:
        """Spawn one daemon worker running the strategy's own run loop.

        ``asyncio.run(strategy.run(venue, stop=stop_event))`` — the strategy
        drives its fetch and dispatches frames itself; the stop event ends the
        run promptly (a well-behaved ``fetch`` checks it). A worker that dies
        (strategy bug) logs loudly and is NOT restarted here — the monitor
        plane sees the divergence.
        """
        if name in self._workers and self._workers[name].is_alive():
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
        self._stops[name] = stop_event
        logs = self.logger

        def _worker() -> None:
            """Run the strategy until the stop event is set.

            A live ``fetch`` delivers the bars it can serve and returns when
            caught up (it never blocks waiting for the next bar), so the worker
            re-invokes ``run`` until stopped: the strategy's own watermark makes
            each pass pick up only new bars, and a bounded wait between passes
            keeps a caught-up tail from spinning. The stop event ends the loop
            promptly.
            """
            try:
                while not stop_event.is_set():
                    asyncio.run(strategy.run(venue, stop=stop_event))
                    stop_event.wait(timeout=0.5)
            except Exception:
                logs.exception(f"[{name}] strategy worker exited with an error")
            finally:
                stop_event.set()

        thread = threading.Thread(target=_worker, name=f"strategy-{name}", daemon=True)
        self._workers[name] = thread
        thread.start()
        self.logger.info(
            f"[{name}] worker started on venue {getattr(venue, 'id', venue)}"
        )

    def _stop_worker(self, name: str) -> None:
        """Signal a worker to stop and join it (bounded wait, never blocks run)."""
        stop_event = self._stops.pop(name, None)
        thread = self._workers.pop(name, None)
        if stop_event is not None:
            stop_event.set()
        if thread is not None and thread.is_alive():
            thread.join(timeout=10.0)
            if thread.is_alive():
                self.logger.warning(f"[{name}] worker did not stop within 10s")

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
    # Supervisor Loop (no shared heartbeat / tick)
    # -------------------------------------------------------------------------
    def run(self) -> None:
        self.logger.info("Starting Unified Trader...")

        # Start the live delayed-SIP minute-bar streams FIRST so bars bank in
        # the in-memory store while strategy workers boot; then start one
        # worker per strategy.
        try:
            self._reconcile_streams()
        except Exception as e:  # pragma: no cover - defensive
            self.logger.warning("bar stream failed to start: %s", e)
        self._start_all_workers()

        # Supervisor loop: poll the config backend and sleep. No per-minute
        # heartbeat tick and no supervisor telemetry — each strategy drives its
        # own cadence (and its own monitor rows) inside its worker; the
        # supervisor only rebalances the strategy book.
        try:
            while True:
                self._poll_config_once()
                self._stop.wait(timeout=30.0)
        except KeyboardInterrupt:
            self.logger.info("Stopping...")
        except Exception as e:
            self.logger.error(f"Supervisor loop error: {e}")
        finally:
            self._stop_all_workers()
            self._stop_streams()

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
