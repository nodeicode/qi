import logging
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from quant.core import StrategyBase
from quant.strategies import (  # layering-ok  (dynamic-load seam)
    get_builder,
    get_strategy,
)

# Builds one strategy instance for a (class, declared config, client) triple.
# The default construction takes no arguments (the class carries its config);
# a host that owns extra seams — a quote source, a bound execution client, a
# telemetry port — passes its own factory in and constructs the strategy with
# them, before the first pass rather than on it. The result is stamped with
# identity attributes that are not part of the ``StrategyBase`` contract, so it
# is typed structurally.
StrategyFactory = Callable[[type[StrategyBase], Any, str], Any]


@dataclass(frozen=True)
class LiveEnv:
    """What the live trader hands a strategy's registered builder.

    One environment per strategy instance the trader composes. ``handlers``
    maps the role a strategy reads ("bars", "quotes", …) to the handler the
    trader built for it, so a builder hands over as many as its strategy
    declares and the strategy itself only ever sees constructor arguments.
    ``client_name`` is the registered broker client the instance trades
    through and ``config`` the config the strategy class declares (``None``
    when it declares none — entry-level overrides are applied by the loader
    after construction).
    """

    handlers: Mapping[str, Any]
    client_name: str
    config: Any


def _default_factory(
    StrategyClass: type[StrategyBase], strat_config: Any, client_name: str
) -> Any:
    """Construct a strategy exactly as an unconfigured loader always has."""
    del strat_config, client_name
    return StrategyClass()


# Client names that imply a live/production environment.
# All other client names are treated as paper/sandbox.
_PROD_CLIENTS = {"prod"}


# The legacy 3-method contract (calculate_indicators / generate_signals /
# manage_trade) was replaced by the declarative single author body
# ``decide(events, portfolio)``. A strategy exposing only those three methods
# and no ``decide`` is a legacy strategy with NO migration shim — it is rejected
# at load time rather than silently run through a pipeline it does not fit.
_LEGACY_THREE_METHODS = (
    "calculate_indicators",
    "generate_signals",
    "manage_trade",
)


def _is_legacy_three_method(strategy) -> bool:
    """True when ``strategy`` is the removed 3-method contract (no ``decide``)."""
    return all(hasattr(strategy, m) for m in _LEGACY_THREE_METHODS) and not hasattr(
        strategy, "decide"
    )


def _construct(
    base_name: str,
    StrategyClass: type[StrategyBase],
    client_name: str,
    *,
    factory: StrategyFactory | None,
    data_handlers: Mapping[str, Any] | None,
) -> Any:
    """Construct one strategy instance for a (strategy entry, client) pair.

    A strategy whose registry entry carries a builder is constructed by that
    builder, which receives this host's :class:`LiveEnv` — the named handlers
    are the only thing injected, so the strategy holds them from construction
    on and never reaches for a provider itself. Every other strategy is
    constructed by *factory* (the host's own construction, defaulting to
    ``StrategyClass()``), which is how data-less strategies and
    plugin-distributed classes keep loading.
    """
    declared_config = getattr(StrategyClass, "config", None)
    builder = get_builder(base_name) if data_handlers is not None else None
    if builder is None or data_handlers is None:
        return (factory or _default_factory)(
            StrategyClass, declared_config, client_name
        )
    return builder(
        LiveEnv(
            handlers=data_handlers,
            client_name=client_name,
            config=declared_config,
        )
    )


def load_strategies(
    config: dict[str, Any],
    clients: dict,
    logger: logging.Logger,
    *,
    raise_on_empty: bool = False,
    factory: StrategyFactory | None = None,
    data_handlers: Mapping[str, Any] | None = None,
) -> list[StrategyBase]:
    """
    Loads one strategy instance per (strategy, client) pair defined in config.

    Config schema per strategy entry:
        {
            "name": "<strategy_name>",
            "clients": ["paper", "paper1", "prod"],  # one or more registered client keys
            "config": {}                               # optional strategy config overrides
        }

    Each (strategy, client) pair becomes an independent instance with a unique
    name of the form "<strategy_name>_<client_name>", its own state bucket,
    data cache, and trading client. The loader stamps the live identity on
    each instance — ``name`` (the unique instance key), ``env`` (``paper`` /
    ``prod`` from the client) and ``client_name`` — as plain attributes; these
    are not part of the ``StrategyBase`` contract, so consumers read them via
    ``getattr`` with a default. With ``raise_on_empty`` the loader raises
    (instead of silently returning an empty book) when the config declared
    strategies but none loaded while clients are registered — the boot-time
    call sites pass ``True`` so a misconfigured basket is loud; update-path
    calls keep the default so a transient load failure never wipes a running
    strategy.

    *data_handlers* is this host's named handler map ("bars", "quotes", …):
    the loader passes it to the builder a strategy registered, and only a
    strategy that registered how to build itself is constructed that way —
    nothing is guessed from the instance or from the venue. A builder reads
    the roles its strategy declares; a role the host did not provide raises
    when the builder asks for it.

    *factory* constructs each remaining instance: ``factory(StrategyClass,
    declared_config, client_name) -> strategy``, where *declared_config* is the
    config the class declares (``StrategyClass.config``, ``None`` when it
    declares none) and *client_name* the registered client key the instance is
    for. The loader applies the entry's ``config`` overrides and stamps the
    live identity on the result, so a factory only has to construct. The
    default construction is ``StrategyClass()``; a plugin that needs to inject
    an execution client or a telemetry port passes its own factory.

    To add a new client, register it in AlpacaDataHandler (via env vars) and
    reference its key in the 'clients' list — no loader changes required.
    """
    strategies = []
    declared = config.get("strategies", [])

    for strat_conf in declared:
        base_name = strat_conf.get("name")
        if not base_name:
            logger.warning("Strategy entry missing 'name', skipping.")
            continue

        client_names = strat_conf.get("clients", ["paper"])
        if not isinstance(client_names, list) or not client_names:
            logger.warning(
                f"Strategy '{base_name}' has invalid or empty 'clients', skipping."
            )
            continue

        try:
            StrategyClass = get_strategy(base_name)
        except Exception as e:
            logger.error(f"Could not load strategy class '{base_name}': {e}")
            continue

        for client_name in client_names:
            if client_name not in clients:
                logger.warning(
                    f"Skipping '{base_name}' for client '{client_name}': client not initialized. "
                    f"Available clients: {list(clients.keys())}"
                )
                continue

            try:
                strategy = _construct(
                    base_name,
                    StrategyClass,
                    client_name,
                    factory=factory,
                    data_handlers=data_handlers,
                )

                # The declarative surface replaced the legacy 3-method contract;
                # a legacy strategy is rejected with no migration shim.
                if _is_legacy_three_method(strategy):
                    logger.error(
                        f"Strategy '{base_name}' for client '{client_name}' exposes only "
                        "the legacy 3-method contract (calculate_indicators / "
                        "generate_signals / manage_trade) with no decide(events, "
                        "portfolio) body — rejected (no migration shim)."
                    )
                    continue

                # Apply Config Overrides — guarded: a ``None`` or read-only
                # config cannot take overrides, and silently discarding them
                # would run the strategy with stale risk knobs.
                overrides = strat_conf.get("config", {})
                strat_config = getattr(strategy, "config", None)
                if overrides:
                    if strat_config is None:
                        logger.error(
                            f"Strategy '{base_name}' for client '{client_name}' has "
                            f"no config object — cannot apply overrides "
                            f"{overrides}, skipping."
                        )
                        continue
                    try:
                        for k, v in overrides.items():
                            setattr(strat_config, k, v)
                    except Exception as exc:
                        logger.error(
                            f"Strategy '{base_name}' for client '{client_name}' has "
                            f"a read-only config ({type(strat_config).__name__}) — "
                            f"cannot apply overrides {overrides}: {exc}, skipping."
                        )
                        continue
                    logger.info(
                        f"Config overrides for '{base_name}' (client '{client_name}'): {overrides}"
                    )

                # Unique name per (strategy, client) — drives state, logs, and data cache keys
                strategy.name = f"{base_name}_{client_name}"
                strategy.env = "prod" if client_name in _PROD_CLIENTS else "paper"
                strategy.client_name = client_name
                # Venue comes from the strategy declaration (class attr or
                # config.venue, which overrides may have just set).
                strategy.venue = getattr(strategy, "venue", "") or getattr(
                    getattr(strategy, "config", None), "venue", ""
                )

                strategies.append(strategy)
                logger.info(
                    f"Initialized strategy: {strategy.name} | "
                    f"client: {client_name} | env: {strategy.env}"
                )
            except Exception as e:
                logger.error(
                    f"Failed to initialize '{base_name}' for client '{client_name}': {e}"
                )

    if raise_on_empty and not strategies and declared and clients:
        registered = ", ".join(str(c) for c in clients)
        raise RuntimeError(
            f"strategy loader produced an empty book: {len(declared)} declared "
            f"config entrie(s) loaded nothing while client(s) are registered "
            f"({registered}). Check strategy names and client keys in the "
            f"config payload."
        )
    return strategies
