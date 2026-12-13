# Unified Trader Utils
# Helper functions for the Unified Trader
import contextvars
import logging
import os
from pathlib import Path

# -----------------------------------------------------------------------------
# Configuration Helpers
# -----------------------------------------------------------------------------

# Resolve the ``quant`` package directory (this module's grandparent, i.e.
# quant/src/quant), where the boot-time ``.environment`` marker file is looked
# up.
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
_ENV_FILE = _PROJECT_ROOT / ".environment"
_VALID_ENVIRONMENTS = {"staging", "prod"}


def resolve_env(logger: logging.Logger) -> str:
    """Return the deployment environment (``staging`` or ``prod``).

    Reads the environment from ``<project_root>/.environment`` (written by
    bootstrap).  Defaults to ``staging`` when the marker file is absent
    (local dev / tests).
    """
    env = "staging"
    if os.path.exists(_ENV_FILE):
        with open(_ENV_FILE) as f:
            env = f.read().strip().lower() or env
        if env not in _VALID_ENVIRONMENTS:
            raise ValueError(
                f"Invalid environment '{env}'. Must be one of {sorted(_VALID_ENVIRONMENTS)}."
            )
    else:
        logger.warning(
            f"Environment marker {_ENV_FILE} not found, defaulting to '{env}'."
        )
    return env


# -----------------------------------------------------------------------------
# System Helpers
# -----------------------------------------------------------------------------


def setup_logging(
    name: str = "UnifiedTrader", log_file: str = "trader.log"
) -> logging.Logger:
    logger = logging.getLogger(name)
    _env_level = os.environ.get("LOG_LEVEL", "INFO").upper()
    _level = getattr(logging, _env_level, logging.INFO)
    logger.setLevel(_level)
    formatter = logging.Formatter(
        "%(asctime)s - %(levelname)s - %(name)s - %(message)s"
    )

    # Clear existing handlers to prevent duplicate output and fd leaks on re-calls
    for _h in logger.handlers[:]:
        _h.close()
        logger.removeHandler(_h)

    # Console Handler
    sh = logging.StreamHandler()
    sh.setFormatter(formatter)
    logger.addHandler(sh)

    # File Handler
    fh = logging.FileHandler(log_file)
    fh.setFormatter(formatter)
    logger.addHandler(fh)

    # quant.core — full LOG_LEVEL; display name remapped to "Engine"
    class _EngineNameFilter(logging.Filter):
        def filter(self, record: logging.LogRecord) -> bool:
            record.name = "Engine"
            return True

    _eng_filter = _EngineNameFilter()
    sh_eng = logging.StreamHandler()
    sh_eng.setFormatter(formatter)
    sh_eng.addFilter(_eng_filter)
    fh_eng = logging.FileHandler(log_file)
    fh_eng.setFormatter(formatter)
    fh_eng.addFilter(_eng_filter)

    engine_log = logging.getLogger("quant.core")
    engine_log.setLevel(_level)
    engine_log.propagate = False
    for _h in engine_log.handlers[:]:
        _h.close()
        engine_log.removeHandler(_h)
    engine_log.addHandler(sh_eng)
    engine_log.addHandler(fh_eng)

    # quant.strategies — WARNING and ERROR logs only; INFO is intentionally
    # suppressed to reduce noise.  propagate=False prevents fallthrough to the
    # root logger so WARNING/ERROR still reach both console and trader.log.
    strat_log = logging.getLogger("quant.strategies")
    strat_log.setLevel(logging.WARNING)
    strat_log.propagate = False
    for _h in strat_log.handlers[:]:
        _h.close()
        strat_log.removeHandler(_h)
    strat_log.addHandler(sh)
    strat_log.addHandler(fh)

    return logger


# -----------------------------------------------------------------------------
# Dispatch-jitter context (strategy loop → worker start)
# -----------------------------------------------------------------------------
# The trader's strategy-dispatch wait (loop → pool → worker start), read by the
# monitor plane. Lives in the live layer next to the trader that sets it; the
# worker wrapper publishes it so monitor events carry dispatch latency without
# any trader↔core coupling.
_tick_dispatch_ctx: contextvars.ContextVar[int] = contextvars.ContextVar(
    "tick_dispatch_ns", default=0
)


def tick_dispatch_ns() -> int:
    """Return the current thread's strategy dispatch wait (ns) or 0."""
    return _tick_dispatch_ctx.get()


def set_tick_dispatch_ns(value: int) -> None:
    """Set the dispatch wait for the calling thread (trader worker wrapper)."""
    _tick_dispatch_ctx.set(max(0, int(value)))
