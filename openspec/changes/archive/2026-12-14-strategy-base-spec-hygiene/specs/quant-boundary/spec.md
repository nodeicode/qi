# Spec Delta

## MODIFIED Requirements

### Requirement: Live layer imports only public quant surfaces

The live layer (`python/`) MUST import `quant` only through public homes
(`quant.utils.*`, `quant.core.protocols` for protocol re-exports, and
`quant.core.strategy` / `quant.core` for `StrategyBase` — the one strategy
base) and MUST NOT import `quant.backtest`, `quant.strategies`,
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

### Requirement: Protocol definitions have a single home

The shared protocol types MUST be defined once: `DataHandlerProtocol` is the
venue's `DataSourceProtocol` (defined in `quant/venue/base.py`) re-exported as
`DataHandlerProtocol` from `quant/core/protocols.py`; `PositionDict` is
defined in `quant/utils/positions.py` and re-exported there. The deleted
engine-era types (`TradingEngine`, `StrategyProtocol`, `ExecutorProtocol`) have
no home. The live layer MUST import these types from `quant.core.protocols`
(or their defining modules), never from a `quant.core.engine` module that no
longer exists.

#### Scenario: Live layer imports a protocol type
- **WHEN** `python/trader.py` or `python/protocols.py` imports
  `DataHandlerProtocol` or `PositionDict`
- **THEN** the import statement reads `from quant.core.protocols import ...`,
  and any `from quant.core.engine import ...` fails lint because the module is
  gone

#### Scenario: Runtime re-export from the engine is impossible
- **WHEN** code tries to import a protocol type from `quant.core.engine`
- **THEN** the import fails — the engine module was deleted with the
  strategy-driven rewrite; types live in their single homes above

#### Scenario: Definition moves before the boundary is repointed
- **WHEN** a type's defining module changes
- **THEN** the single defining module updates with the type, re-exports are
  repointed in the same change, and the ban list is adjusted before the move
  lands
