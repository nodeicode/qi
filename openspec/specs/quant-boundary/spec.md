# quant-boundary Specification

## Purpose

Define the durable import/module boundary between the live layer (`python/`) and
the `quant` submodule internals: which modules the live layer may import, where
shared helpers and protocol definitions live, and how the boundary is enforced
so it cannot silently rot as the codebase grows.

## Requirements

### Requirement: Live layer imports only public quant surfaces

The live layer (`python/`) MUST import `quant` only through public homes
(`quant.utils.*` for shared helpers, `quant.venue.base` / `quant.config.base`
for protocol types, and `quant.core.strategy` / `quant.core` for `StrategyBase`
— the one strategy base) and MUST NOT import `quant.backtest`, `quant.strategies`,
`quant.core._utils`, `quant.data._times`, or any other `quant/*/_*.py` private
module. The `python/` lint configuration MUST ban these modules at the AST
level (ruff `TID251` `banned-api`). There is no `quant.core.engine` anymore —
the deleted `TradingEngine` is absent from the boundary.

#### Scenario: Live executor already imports a banned module
- **WHEN** `python/` code contains `from quant.backtest.utils import calculate_entry_time`
- **THEN** `cd python && uv run ruff check .` fails with the TID251 ban message
  for `quant.backtest`, and the import must be rewritten to
  `quant.utils.time` for CI to pass

#### Scenario: Private alpha stays out of the order path
- **WHEN** an executor imports `quant.strategies.example_equity.utils` to snap IC strikes
- **THEN** the import fails lint with the `quant.strategies` ban message, and the
  only permitted strategy import in `python/` is the single dynamic-load line in
  `quant/live/strategy_loader.py` (with the inline `# layering-ok`)

#### Scenario: New private module must be adopted by the bans
- **WHEN** a developer adds a new `quant/*/_*.py` module and the live layer imports it
- **THEN** the AST layering test fails until the module is adopted by the bans
  or the import is repointed to a public home

### Requirement: Shared helpers live in quant.utils leaf modules

`PositionDict` and `build_position_dict` MUST be defined in
`quant/utils/positions.py`; entry-time and closed-bar selection math MUST live
in `quant/utils/time.py`; options/IC helpers MUST live in `quant/utils/options.py`.
Both the live layer and the backtest package MUST import these helpers from
their `quant.utils.*` home. `quant/utils/` MUST remain a leaf package (no
imports from `quant/core/`); the dependency edge runs strictly
`quant/core` → `quant/utils`.

#### Scenario: Both sides of the boundary use the same builder
- **WHEN** backtest fill logic and the live layer build an iron-condor
  position
- **THEN** both import `build_ic_position` from `quant.utils.options`, and
  neither reaches an executor tree — helpers come from `quant.utils.*` only
  (positions / time / options)

#### Scenario: utils stays a leaf package
- **WHEN** a new module in `quant/utils/` needs a shared helper
- **THEN** it imports it from another `quant.utils.*` module or the standard
  library, never from `quant.core.*`, keeping the utils → core dependency edge
  at zero

### Requirement: Protocol definitions have a single home

Every shared protocol type MUST be defined once, in the module that owns the
seam it describes: `Venue`, `CalendarProtocol` and `ExecutionClientProtocol` in
`quant/venue/base.py`; `ConfigSource` in `quant/config/base.py`; `PositionDict`
in `quant/utils/positions.py` and re-exported from `quant.core`. There is no
`quant.core.protocols` re-export module — a type is imported from the module
that defines it, so a second copy of a contract cannot exist. Data access has
no protocol at all: a handler is a concrete object whose `get_data(instrument,
kind, cadence, start, end)` a strategy calls directly. The deleted engine-era
types (`TradingEngine`, `StrategyProtocol`, `ExecutorProtocol`) have no home.

#### Scenario: Live layer imports a protocol type
- **WHEN** `python/trader.py` imports `PositionDict` or a venue protocol
- **THEN** the import names the defining module (`quant.utils.positions`,
  `quant.venue.base`), and any `from quant.core.protocols import ...` fails
  because that module does not exist

#### Scenario: No data protocol to conform to
- **WHEN** a handler is offered to a strategy
- **THEN** it needs no base class and no protocol conformance — the only
  requirement is the `get_data` read the strategy calls

#### Scenario: Definition moves before the boundary is repointed
- **WHEN** a type's defining module changes
- **THEN** the single defining module updates with the type, re-exports are
  repointed in the same change, and the ban list is adjusted before the move
  lands

### Requirement: quant submodule enforces internal layering bans

The `quant/` ruff configuration MUST ban `quant.backtest` and
`quant.strategies` (importable only from their own packages and `tests/**`),
via ruff `TID251` `banned-api`. Per-file `TID251` exemptions MUST be limited
to `src/quant/backtest/**`, `src/quant/strategies/**`, and `tests/**`, keeping
the bans active by default in `core`, `utils`, `data`, and any new package.
`quant.core.engine` no longer exists, so nothing is (or may be) re-exported
from it; protocol types are imported from the module that defines them.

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
  imported from its defining module (`quant.utils.positions` /
  `quant.venue.base` / `quant.config.base`)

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

### Requirement: quant.utils leaf is AST-enforced

`quant/utils/` MUST import only from sibling `quant.utils.*` modules and the
standard library. A test gate MUST fail if any module under `src/quant/utils/`
imports `quant.core`, `quant.data`, `quant.backtest`, or `quant.strategies`, so
the leaf invariant is enforced at CI rather than by a grep convention (an
allowlist cannot be expressed in `TID251` `banned-api`).

#### Scenario: Leaf module imports core
- **WHEN** a module under `src/quant/utils/` adds `from quant.core.sizing import ...`
- **THEN** the import-layering test fails, and the shared helper must instead be
  imported from a sibling `quant.utils.*` module

### Requirement: Iron-condor position state is carried in a shared typed envelope

The IC strike/direction bundle (`K_LP`, `K_SP`, `K_SC`, `K_LC`, `IC_Direction`)
SHALL be declared once as a shared, typed structure in `quant/utils/options.py`
and accessed through that single declaration by the engine, the strategy, both
executors, and the monitor — never grown ad hoc as an untyped `**extra`
grab-bag on the root `PositionDict`. The payload is intentionally not opaque to
core, which reads the strikes for distance-to-strike reconciliation.

#### Scenario: Both sides of the boundary use one typed declaration
- **WHEN** a position is built or a manage decision reads IC strikes
- **THEN** the strike fields resolve from the shared typed envelope in
  `quant/utils/options.py`, and adding a new strategy-specific key requires no
  edit to `PositionDict` in `quant/utils/positions.py`

#### Scenario: The sidecar reconciles on strikes
- **WHEN** the correctness sidecar computes distance-to-strike for parity
- **THEN** it reads `K_SP`/`K_SC` through the shared typed envelope, with a
  guaranteed type for the returned value rather than a `dict.get(..., 0)`

### Requirement: Live position records are validated at every boundary

Untyped position records SHALL be validated by the boundary type-guard
(`is_live_ic_position` shape check) wherever they enter live logic, and crash
recovery (`python/trader.py` loading `trader_state.json`) MUST validate or
reject partial records loudly rather than casting them in as
`LivePositionDict`.

#### Scenario: Recovery rejects a partial record
- **WHEN** `trader_state.json` holds a live IC position missing a required IC
  or `OccSymbol` key
- **THEN** recovery does not cast it in as `LivePositionDict`; it is flagged
  and fails closed instead of being treated as a valid position

#### Scenario: Untyped dict is guarded before executor use
- **WHEN** an untyped position dict reaches a live executor
- **THEN** it passes `is_live_ic_position` before being treated as
  `LivePositionDict` and used for closing/management

### Requirement: Cross-cutting strike reads never silently disable logic

Shared code that reads the shared IC envelope MUST NOT degrade behavior
silently when a required field is absent. Reads SHALL be derived from an
already-validated boundary; an absent required field MUST fail loudly or be
explicitly handled, never defaulted to `0` such that proximity-exit logic
silently turns off.

#### Scenario: Missing strike no longer flips exit logic off
- **WHEN** a manage position lacks a required strike field
- **THEN** the proximity-exit path raises or explicitly guards the missing
  field instead of substituting `0` and silently disabling the band

### Requirement: Position contract tests enforce round-trip and boundary invariants

The position-contract test gate SHALL assert round-trip opacity (extra keys
survive serialize/reload) and boundary validation (partial records are
rejected by the guard). It MUST NOT assert negative key-presence on the shared
type (e.g. `"K_LP" not in PositionDict.__annotations__`).

#### Scenario: Extra keys survive a full save/reload round-trip
- **WHEN** a live IC position with strike and `OrderIds` keys is serialized to
  JSON and reloaded
- **THEN** all extra keys survive intact and the reloaded record still passes
  `is_live_ic_position`

#### Scenario: Partial record rejected by the guard
- **WHEN** a fixture position is missing a required IC key
- **THEN** `is_live_ic_position` returns `False` and the fixture is rejected
  before any engine/manage path consumes it
