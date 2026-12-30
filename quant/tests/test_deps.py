"""Dependency surface tests.

Guards the lean base install:
  - the declared base dependencies are exactly the third-party packages
    ``quant/src`` imports, so the dependency list never drifts from the code
    and a package nothing imports is not part of every ``uv sync``;
  - the base import graph (core/backtest/portfolio/venue/utils/observability)
    imports with every optional package blocked — the broker client, the
    Databento SDK, and every package the SDK dropped;
  - no shipped module imports a dropped package, and the optional provider SDK
    is only ever imported inside the code that uses it, never at module scope.
"""

from __future__ import annotations

import ast
import subprocess
import sys
import tomllib
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[2]
_SRC = _ROOT / "quant" / "src" / "quant"

_BASE_MODULES = (
    "quant",  # package __init__ (empty) + the import chain below
    "quant.core",
    "quant.backtest",
    "quant.portfolio",
    "quant.venue",
    "quant.utils",
    "quant.observability",
)

# Packages the base install does not provide: the broker client and the
# Databento SDK sit behind extras, the JIT/indicator stack was cut before.
# Importing the base graph must not need any of them.
_OPTIONAL_ROOTS = ("alpaca", "boto3", "databento", "numba", "talib", "lightgbm")

# Dropped from the dependency list because nothing in quant/src imports them.
# Naming one again without an importer would put dead weight back in the base
# install; naming one with an importer means the dependency list under-declares.
_DROPPED_ROOTS = (
    "sklearn",  # scikit-learn
    "xgboost",
    "joblib",
    "hmmlearn",
    "textblob",
    "massive",
    "dhanhq",
    "matplotlib",
    "requests",
    "scipy",
    "dotenv",  # python-dotenv
)

# Base dependency (as declared in pyproject.toml) -> the one import root
# quant/src uses for it. Spelled out rather than derived from the name because
# a distribution name is not always its module (opentelemetry-api ships
# `opentelemetry`).
_BASE_DEP_ROOTS = {
    "numpy": "numpy",
    "pandas": "pandas",
    "pyarrow": "pyarrow",
    "quantstats": "quantstats",
    "opentelemetry-api": "opentelemetry",
    "opentelemetry-sdk": "opentelemetry",
}


def _project() -> dict:
    """The ``[project]`` table of this checkout's pyproject.toml."""
    text = (_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    return tomllib.loads(text)["project"]


def _dependency_name(spec: str) -> str:
    """The bare distribution name of a requirement string (``x-y[extra]>=1`` -> ``x-y``)."""
    name: list[str] = []
    for ch in spec.lower():
        if not (ch.isalnum() or ch in "-_."):
            break
        name.append(ch)
    return "".join(name)


def _import_roots(node: ast.AST) -> set[str]:
    """First-level module names a node imports (relative imports excluded)."""
    if isinstance(node, ast.Import):
        return {alias.name.split(".")[0] for alias in node.names}
    if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
        return {node.module.split(".")[0]}
    return set()


def _blocked_import_guard(blocked: tuple[str, ...]) -> str:
    """Source for a fresh interpreter that refuses to import *blocked*."""
    return (
        "import builtins\n"
        "_real = builtins.__import__\n"
        f"_blocked = {blocked!r}\n"
        "def _guard(name, *a, **k):\n"
        "    r = name.split('.')[0]\n"
        "    if r in _blocked: raise ImportError(f'{name} blocked')\n"
        "    return _real(name, *a, **k)\n"
        "builtins.__import__ = _guard\n"
    )


def _subprocess_python(code: str) -> str:
    return subprocess.check_output(  # noqa: S603 - argv list, no shell
        [sys.executable, "-c", code], text=True
    )


def test_base_dependency_list_is_the_imported_set():
    """The base dependencies are exactly what quant/src imports.

    A package nothing imports is dead weight in every install; an importer
    without a declared dependency breaks the base install. Both are drift
    between pyproject.toml and the code, so assert the two agree.
    """
    declared = {_dependency_name(spec) for spec in _project()["dependencies"]}
    assert declared == set(_BASE_DEP_ROOTS)

    imported: set[str] = set()
    for f in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
        for node in ast.walk(tree):
            imported.update(_import_roots(node))

    undeclared = {d: r for d, r in _BASE_DEP_ROOTS.items() if r not in imported}
    assert not undeclared, f"declared but never imported by quant/src: {undeclared}"


def test_base_import_graph_is_brokerless():
    """A fresh interpreter importing the base package pulls no optional extras."""
    imports = ";".join(f"import {m}" for m in _BASE_MODULES)
    watched = _OPTIONAL_ROOTS
    code = (
        "import sys\n" + imports + "\n" + "print('PULLED=' + ','.join(x for x in "
        f"{watched!r} if x in sys.modules))\n"
    )
    pulled = _subprocess_python(code).split("PULLED=", 1)[-1].strip()
    assert pulled == "", f"base import graph pulled optional deps: {pulled!r}"


def test_base_imports_with_optional_runtime_blocked():
    """Blocking the optional extras still imports the base package.

    Runs in a fresh interpreter with ``__import__`` patched to refuse the
    optional provider SDKs and every dropped package — if the base graph needed
    any of them at import time, this subprocess would fail with ImportError.
    """
    guard = _blocked_import_guard((*_OPTIONAL_ROOTS, *_DROPPED_ROOTS))
    imports = ";".join(f"import {m}" for m in _BASE_MODULES)
    out = _subprocess_python(guard + imports + "\nprint('OK')\n")
    assert "OK" in out


def test_data_handler_imports_without_provider_sdk_or_dotenv():
    """`quant.data.data_handler` imports with no Databento SDK and no dotenv.

    The Databento SDK is an extra and credentials arrive from the host, so the
    live handler module must import with both absent — no module-scope provider
    import, no checkout-relative ``.env`` read at import.
    """
    guard = _blocked_import_guard(("databento", "dotenv"))
    code = guard + "import quant.data.data_handler\nprint('OK')\n"
    out = _subprocess_python(code)
    assert "OK" in out


def test_no_shipped_module_imports_a_dropped_dependency():
    """Every dropped package is really gone, including from lazy imports."""
    offenders: list[str] = []
    for f in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
        for node in ast.walk(tree):
            for root in sorted(_import_roots(node) & set(_DROPPED_ROOTS)):
                offenders.append(f"{f.relative_to(_SRC)}:{node.lineno}: imports {root}")
    assert not offenders, "shipped modules import dropped dependencies:\n" + "\n".join(
        offenders
    )


def test_optional_provider_sdk_is_not_imported_at_module_scope():
    """The Databento SDK is imported only where it is used, never on import."""
    offenders: list[str] = []
    for f in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
        for node in tree.body:
            if "databento" in _import_roots(node):
                offenders.append(f"{f.relative_to(_SRC)}:{node.lineno}")
    assert not offenders, (
        "module-scope Databento SDK import — an install without the extra "
        "could not import these:\n" + "\n".join(offenders)
    )


def test_provider_sdks_are_extras_not_base_dependencies():
    """The Alpaca client and the Databento SDK are extras, not base deps."""
    project = _project()
    extras = project["optional-dependencies"]
    assert {"alpaca", "databento"} <= set(extras)

    base = {_dependency_name(spec) for spec in project["dependencies"]}
    for extra in ("alpaca", "databento"):
        for spec in extras[extra]:
            assert _dependency_name(spec) not in base


def test_no_shipped_module_imports_ta_lib_or_numba():
    """The indicator library and the JIT stack stay out of the shipped code."""
    offenders: list[str] = []
    for f in sorted(_SRC.rglob("*.py")):
        tree = ast.parse(f.read_text(encoding="utf-8"), filename=str(f))
        for node in ast.walk(tree):
            for root in sorted(_import_roots(node) & {"talib", "numba"}):
                offenders.append(f"{f.relative_to(_SRC)}: imports {root}")
    assert not offenders, "shipped modules still import ta-lib/numba:\n" + "\n".join(
        offenders
    )
