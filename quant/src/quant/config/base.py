"""Runtime-config primitives — the shared source contract and payload validation.

Configuration is a passive, version-checked poll with pluggable backends
(spec `runtime-config`). ``ConfigSource`` is the backend protocol: a single
cheap backend call (file stat / SSM get / env check) that reports the current
``(version, raw payload)`` pair. ``BaseConfigSource`` supplies the generic poll
machinery every backend shares:

* **version short-circuit** — an unchanged version returns ``None`` without
  re-parsing the payload (the hot path stays one lightweight backend call);
* **adopt-once validation** — an invalid payload is refused while its version
  is committed, so the error is logged once per version and prior config stays
  active (the operator bumps the version to retry);
* **silent poll errors** — a backend error returns ``None`` and prior config
  stays active, never raising.

Backend-specific behavior (SSM IMDS region + ``Version`` semantics, boto3)
lives in its own module (``quant.config.ssm``) — not here in the core.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Protocol, runtime_checkable

_LOG = logging.getLogger(__name__)

# Backend version token: int (SSM Version), (mtime_ns, size) (file), str (env).
# Concrete union so the poll machinery and `last_version` are typed, not opaque.
ConfigVersion = int | tuple[int, int] | str


class ConfigPayloadError(ValueError):
    """A raw backend payload could not be parsed or failed schema validation."""


@runtime_checkable
class ConfigSource(Protocol):
    """Pluggable runtime-config backend (spec `runtime-config`).

    ``scan()`` is the single lightweight backend call. It returns
    ``(version, raw_payload)`` on success and ``None`` on any poll error — it
    must never raise, so poll errors stay silent and the previously-adopted
    config stays active. ``poll()`` is the spec contract: a validated config
    dict only when the backend's content version changed, ``None`` otherwise.
    """

    name: str

    def present(self) -> bool:
        """True when the backend is configured and should hold a payload.

        A zero-config (no-AWS) start is legitimate only when no backend is
        present: an absent file, an unset env var, or an unpicked cloud
        parameter. An explicitly selected backend that yields nothing on the
        first poll is a boot problem, not a quiet start — ``present()`` lets
        the runtime distinguish the two without reaching into backend internals.
        """
        raise NotImplementedError

    @property
    def last_version(self) -> ConfigVersion | None:
        """The backend version last seen (``None`` before the first poll)."""
        raise NotImplementedError

    def scan(self) -> tuple[ConfigVersion, str | None] | None:
        """Return ``(current_version, raw_payload)`` or ``None`` on poll error."""
        raise NotImplementedError

    def poll(self, logger: logging.Logger | None = None) -> dict[str, Any] | None:
        """Validated config only on version change; ``None`` unchanged/on error."""
        raise NotImplementedError


def validate_config(config: object) -> bool:
    """Schema guard: a dict with a ``strategies`` list of ``{name: str, ...}``.

    An empty ``strategies`` list is valid — a "pause all" payload. Reference
    resolution (venue/strategy names) happens at apply time in the runtime's
    strategies layer, not in the generic shell.
    """
    if not isinstance(config, dict):
        return False
    d = dict(config)
    strategies = d.get("strategies")
    if not isinstance(strategies, list):
        return False
    for entry in strategies:
        if not isinstance(entry, dict):
            return False
        if not isinstance(dict(entry).get("name"), str):
            return False
    return True


def parse_config(raw: object) -> dict[str, Any]:
    """Coerce a backend payload to a validated config dict.

    Accepts a JSON ``str``/``bytes`` payload or an already-parsed dict; raises
    :class:`ConfigPayloadError` on any parse or schema failure. The raw value
    is intentionally broad (``object``) because a backend payload is opaque
    until it is decoded and validated here.
    """
    if isinstance(raw, (bytes, bytearray)):
        raw = bytes(raw).decode("utf-8")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError as e:
            raise ConfigPayloadError(f"JSON parse error: {e}") from e
    if not validate_config(raw):
        raise ConfigPayloadError("payload failed schema validation")
    if not isinstance(raw, dict):
        raise ConfigPayloadError("payload failed schema validation")
    # Rebuild as a homogeneously-typed dict: ``raw`` was validated as a
    # dict-of-anything, but the decoder does not narrow it further, so a fresh
    # ``dict[str, Any]`` is constructed from its items.
    return {str(k): v for k, v in raw.items()}


class BaseConfigSource:
    """Generic poll machinery shared by every backend.

    Subclasses set ``name`` and implement :meth:`scan` (the single cheap backend
    call). Do not override :meth:`poll` — it implements the spec contract.
    """

    name: str = "config"

    def __init__(self, *, logger: logging.Logger | None = None) -> None:
        self._config_logger = logger
        self._last_version: ConfigVersion | None = None

    @property
    def last_version(self) -> ConfigVersion | None:
        """The backend version last seen (``None`` before the first poll)."""
        return self._last_version

    def present(self) -> bool:
        """An explicitly selected backend is present by default.

        Backends that can be absent (a missing config file, an unset env var)
        override this to check their underlying source; cloud backends are
        present by selection.
        """
        return True

    def scan(self) -> tuple[ConfigVersion, str | None] | None:  # pragma: no cover
        raise NotImplementedError

    def poll(self, logger: logging.Logger | None = None) -> dict[str, Any] | None:
        """Return a validated config dict only when the backend version changed.

        * unchanged version -> ``None`` (payload never touched or re-parsed);
        * backend error (``scan()`` -> ``None``) -> ``None``, silent, prior
          config stays active;
        * new version that fails parse/validation -> version committed, error
          logged once, ``None`` (invalid-payload-once).

        Never raises.
        """
        lg = logger or self._config_logger or _LOG
        scanned = self.scan()
        if scanned is None:
            return None
        version, raw = scanned
        if version == self._last_version:
            return None
        try:
            config = parse_config(raw)
        except ConfigPayloadError as e:
            self._last_version = version  # commit: log once, operator bumps to retry
            lg.error(
                "[%s] v%s invalid payload — keeping prior config: %s",
                self.name,
                version,
                e,
            )
            return None
        self._last_version = version
        lg.info("[%s] config updated (version %s).", self.name, version)
        return config
