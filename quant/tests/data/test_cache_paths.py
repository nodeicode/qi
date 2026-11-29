"""Tests for machine-level cache-root resolution (``cache/paths.py``)."""

from __future__ import annotations

from pathlib import Path

from quant.data.cache.paths import resolve_cache_root


def test_env_override_wins(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("QI_CACHE_DIR", str(tmp_path / "custom"))
    assert resolve_cache_root() == tmp_path / "custom"


def test_empty_env_falls_through_to_posix_default(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("QI_CACHE_DIR", "")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert resolve_cache_root() == tmp_path / ".qi" / "cache"


def test_absent_env_falls_through_to_posix_default(monkeypatch, tmp_path) -> None:
    monkeypatch.delenv("QI_CACHE_DIR", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    assert resolve_cache_root() == tmp_path / ".qi" / "cache"


def test_handler_default_create_no_repo_local_cache(monkeypatch, tmp_path) -> None:
    """A handler with the default root uses the machine root, not a repo checkout."""
    from quant.data.data_handler import AlpacaDataHandler

    monkeypatch.delenv("QI_CACHE_DIR", raising=False)
    monkeypatch.delenv("LOCALAPPDATA", raising=False)
    # Dummy non-empty keys so the Alpaca clients validate credentials at
    # construction; no network call is made here.
    monkeypatch.setenv("ALPACA_API_KEY", "test")
    monkeypatch.setenv("ALPACA_API_SECRET", "test")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    handler = AlpacaDataHandler()

    # The handler's cache engine rooted under the machine-level default, not
    # anywhere in the repository checkout.
    engine_root = Path(handler._cache._engine.root)
    assert engine_root == tmp_path / ".qi" / "cache" / "arrow_ipc_v1"
    repo_root = Path(__file__).resolve().parents[2]
    try:
        engine_root.relative_to(repo_root)
        raise AssertionError("cache engine root must not be inside the repository")
    except ValueError:
        pass  # not under repo_root — expected
