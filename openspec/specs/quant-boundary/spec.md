# quant-boundary Specification

## Purpose

Define the durable import boundary inside the `quant` package — which modules
may import which, where shared protocols are defined, and how the boundary is
enforced — so it cannot silently rot as the codebase grows. The same boundary
applies to anything outside the package that imports it, including a host script
such as `examples/live_host.py`: importing a private module is how a boundary
starts to leak.

## Requirements

### Requirement: Hosts import only public quant surfaces

A host that embeds the SDK (a script, a deployment entry point, an example under
`examples/`) MUST import `quant` through its public homes — `quant.core` for
`StrategyBase` / `Delivered`, `quant.venue` for the venue and its protocol types,
`quant.data` and `quant.data.data_handler` for handlers, `quant.portfolio`,
`quant.instruments`, `quant.observability` and `quant.monitor` — and MUST NOT
reach into `quant.backtest` (the simulator), `quant.strategies` (private alpha),
or any `quant/<package>/_*.py` private module.

#### Scenario: A host imports the pipeline, not the simulator
- **WHEN** a host script imports the strategy base and a venue
- **THEN** it imports them from `quant.core` / `quant.venue`, and an import of
  `quant.backtest` or `quant.strategies` from host code is rejected in review

#### Scenario: Private alpha stays out of the order path
- **WHEN** code outside `src/quant/strategies/**` imports a strategy package
- **THEN** the layering test fails, because only the strategy package and the
  test suite may import `quant.strategies`

### Requirement: Shared helpers live in quant.utils leaf modules

Closed-bar selection, cadence math and fill-pricing helpers MUST live in
`quant/utils/` (e.g. `quant/utils/time.py`, `quant/utils/fills.py`) and be
imported from that home by every consumer. `quant/utils/` MUST remain a leaf
package (no imports from `quant/core/`); the dependency edge runs strictly
`quant/core` → `quant/utils`.

#### Scenario: Both sides of the boundary use the same helper
- **WHEN** the backtest fill engine and a venue both need the closed-bar
  boundary
- **THEN** both import it from `quant.utils.time`, and neither re-implements it

#### Scenario: utils stays a leaf package
- **WHEN** a new module in `quant/utils/` needs a shared helper
- **THEN** it imports it from another `quant.utils.*` module or the standard
  library, never from `quant.core.*`, keeping the utils → core dependency edge
  at zero

### Requirement: Protocol definitions have a single home

Every shared protocol type MUST be defined once, in the module that owns the
seam it describes: `Venue`, `CalendarProtocol` and `ExecutionClientProtocol` in
`quant/venue/base.py`. There is no `quant.core.protocols` re-export module — a
type is imported from the module that defines it, so a second copy of a contract
cannot exist. Data access has no protocol at all: a handler is a concrete object
whose `get_data(instrument, kind, cadence, start, end)` a strategy calls
directly.

#### Scenario: A host imports a protocol type
- **WHEN** a host script imports a venue protocol
- **THEN** the import names the defining module (`quant.venue.base`), and any
  `from quant.core.protocols import ...` fails because that module does not
  exist

#### Scenario: No data protocol to conform to
- **WHEN** a handler is offered to a strategy
- **THEN** it needs no base class and no protocol conformance — the only
  requirement is the `get_data` read the strategy calls

### Requirement: Internal layering is enforced by a test, not a convention

`quant/tests/test_import_layering.py` MUST scan the package at the AST level and
fail when: any module under `src/quant/utils/` imports `quant.core`,
`quant.data`, `quant.backtest` or `quant.strategies`; or any module outside
`src/quant/backtest/**` and `src/quant/strategies/**` imports one of those two
terminal packages without an inline `# layering-ok` marker on the import line.
A sanctioned cross-leaf import carries that marker, and the exemption lives next
to the import it explains.

#### Scenario: Core imports the simulator
- **WHEN** a module under `src/quant/core/` adds `import quant.backtest`
- **THEN** the layering test fails, and core must not depend on the simulator

#### Scenario: A sanctioned import is marked in place
- **WHEN** a non-terminal module genuinely needs a terminal-package import
- **THEN** the import line carries `# layering-ok` with the reason, and the
  test passes

#### Scenario: Leaf module imports core
- **WHEN** a module under `src/quant/utils/` adds `from quant.core.sizing import ...`
- **THEN** the import-layering test fails, and the shared helper must instead be
  imported from a sibling `quant.utils.*` module

### Requirement: Package-internal modules are private by suffix

A module that is internal to one package MUST be named with a `_` prefix (e.g.
`quant/core/_utils.py`, `quant/data/_times.py`, `quant/venue/_registry.py`), and
the package's `__init__` MUST publish the names callers use. The suffix is what
marks a module as not-a-contract: a caller outside the package prefers the
package's public surface, and a helper that several packages genuinely share
belongs in `quant.utils.*` rather than becoming a de-facto public private
module.

#### Scenario: A package keeps its own registry
- **WHEN** a package exposes a name registry (venues, strategies)
- **THEN** the registry module is private (`_registry.py`) and the package's
  `__init__` publishes the functions callers use

#### Scenario: A shared helper finds a public home
- **WHEN** a helper that started inside one package is needed by another
- **THEN** it moves to `quant.utils.*` (or the owning package's public module)
  instead of the other package importing the private module directly
