"""Machine-level cache-root resolution for the shared on-disk data cache."""

from __future__ import annotations

import os
from pathlib import Path


def resolve_cache_root() -> Path:
    """Return the machine-level cache root shared by all checkout locations.

    Resolution order: the ``QI_CACHE_DIR`` environment variable when set and
    non-empty, else a platform default user-writable directory
    (``~/.qi/cache`` on POSIX, ``%LOCALAPPDATA%\\qi\\cache`` on Windows). The
    default is never inside a repository checkout, so every worktree and
    clone on a machine shares one populated cache instead of re-downloading
    and re-materializing the same market data from scratch. Callers that
    need their own root pass an explicit ``cache_dir`` and bypass this.
    """
    env = os.environ.get("QI_CACHE_DIR")
    if env:
        return Path(env).expanduser()
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        base = (
            Path(local_app_data)
            if local_app_data
            else Path.home() / "AppData" / "Local"
        )
        return base / "qi" / "cache"
    return Path.home() / ".qi" / "cache"


def resolve_option_cache_root() -> Path:
    """Return the machine-level root of the historical option-quote cache.

    Resolution order: the ``QI_OPTION_CACHE_DIR`` environment variable when set
    and non-empty, else ``resolve_cache_root() / "options"`` — the sibling the
    market-data path writes option series to. Option quotes are much larger than
    the bar series they sit beside, so the directory can be pointed at a
    different volume without moving the bar cache too. Like the bar root it is
    never inside a repository checkout, so every clone on a machine shares one
    populated cache.
    """
    env = os.environ.get("QI_OPTION_CACHE_DIR")
    if env:
        return Path(env).expanduser()
    return resolve_cache_root() / "options"
