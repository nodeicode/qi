# Spec Delta

## MODIFIED Requirements

### Requirement: quant submodule enforces internal layering bans

The `quant/` ruff configuration MUST ban `quant.backtest` and
`quant.strategies` (importable only from their own packages and `tests/**`),
via ruff `TID251` `banned-api`. Per-file `TID251` exemptions MUST be limited
to `src/quant/backtest/**`, `src/quant/strategies/**`, and `tests/**`, keeping
the bans active by default in `core`, `utils`, `data`, and any new package.
`quant.core.engine` no longer exists, so nothing is (or may be) re-exported
from it; protocol types are imported from `quant.core.protocols` or their
defining modules.

#### Scenario: Core imports the simulator
- **WHEN** a module under `src/quant/core/` adds `import quant.backtest`
- **THEN** `cd quant && uv run ruff check .` fails with the `quant.backtest`
  ban message, and core must not depend on the simulator

#### Scenario: Private alpha leaves the leaf
- **WHEN** a non-strategy, non-test module in `quant` imports `quant.strategies`
- **THEN** ruff fails with the `quant.strategies` ban message; the only
  permitted importers are `src/quant/strategies/**` and `tests/**`

#### Scenario: Protocol type re-exported from the engine
- **WHEN** `quant` code tries to import a protocol type from
  `quant.core.engine`
- **THEN** the import fails — the engine module was deleted — and the type is
  imported from `quant.core.protocols` or its defining module
  (`quant.utils.positions` / `quant.venue.base`)

### Requirement: quant.core._utils stays private to core

`quant/core/_utils.py` MUST be importable only from within `src/quant/core/**`
and `tests/**`. The shared helpers it hosts MUST be relocated to `quant/utils/*`
so no non-core, non-test module needs it, including `SESSION_CLOCKS` (→
`quant/utils/time.py`) and `check_ic_spread_gate` (→ `quant/utils/options.py`),
so no `quant` package outside core carries a `quant.core._utils` import and
needs no `TID251` exemption for it.

#### Scenario: Simulator reads session clocks
- **WHEN** `quant/backtest/utils.py` uses `SESSION_CLOCKS`
- **THEN** it imports it from `quant.utils.time`, not `quant.core._utils`, so
  the strict `quant.core._utils` ban requires no backtest exemption

#### Scenario: IC spread gate moves with its sibling
- **WHEN** backtest fill logic checks `check_ic_spread_gate`
- **THEN** it imports it from `quant.utils.options` alongside
  `check_ic_credit_gates`, keeping all IC gate logic in one options home
