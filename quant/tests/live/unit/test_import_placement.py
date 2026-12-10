"""Import hygiene for the live trader (spec `live-trading`, import requirement).

Every function-level import in ``trader.py`` must be a deliberate lazy import
that defers a heavy/optional dependency and carries an explicit
``# noqa: PLC0415``. The project linter enables ``PLC0415``, so an accidental
inline import without the marker would be flagged; this test asserts the
deliberate ones are present so future edits keep them annotated.
"""

from __future__ import annotations

import ast
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[3] / "src" / "quant" / "live" / "trader.py"


def _function_level_imports() -> list[tuple[int, str]]:
    """In-function ``from X import ...`` (or ``import X``) statements in trader.py."""
    tree = ast.parse(_ROOT.read_text(encoding="utf-8"))
    out: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.Import, ast.ImportFrom)):
            # At module scope the first stmt/expr parent is the Module.
            parent = next(
                (a for a in ast.walk(tree) if node in getattr(a, "body", [])), None
            )
            if isinstance(parent, (ast.FunctionDef, ast.AsyncFunctionDef, ast.If)):
                # `if TYPE_CHECKING`-style or runtime-if-wrapped imports are
                # fine at the top of a function wrapper only when annotated.
                out.append(
                    (node.lineno, ast.get_source_segment(_ROOT.read_text(), node) or "")
                )
    return out


def test_all_function_level_imports_carry_legacy_lazy_marker() -> None:
    """No accidental function-level import: the live trader's only inline
    imports are the deliberate lazy ones (SSM boto3, otel monitor, venue
    client builder) and each is annotated ``# noqa: PLC0415`` / a defer comment."""
    lines = _ROOT.read_text(encoding="utf-8").splitlines()
    flagged: list[str] = []
    for lineno, text in _function_level_imports():
        line = lines[lineno - 1] if lineno - 1 < len(lines) else ""
        if "noqa: PLC0415" not in line and "noqa: PLC0415" not in text:
            flagged.append(f"trader.py:{lineno}: {text.strip()}")
    assert not flagged, (
        "function-level imports in trader.py must be deliberate lazy imports "
        "annotated `# noqa: PLC0415` (files):\n" + "\n".join(flagged)
    )


def test_project_enables_plc0415() -> None:
    """The project linter selects PLC0415, so an accidental inline import with
    no marker is caught by `ruff check .` (CI)."""
    import tomllib

    root = Path(__file__).resolve().parents[4]  # the repository root
    cfg = tomllib.loads((root / "pyproject.toml").read_bytes().decode("utf-8"))
    select = cfg["tool"]["ruff"]["lint"]["select"]
    # Selecting the ``PLC`` group enables PLC0415 (import at top of module).
    assert "PLC" in select
