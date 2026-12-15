# Spec Delta

## MODIFIED Requirements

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
