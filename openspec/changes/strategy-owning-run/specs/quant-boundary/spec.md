# Spec Delta

## REMOVED Requirements

### Requirement: quant.core._utils stays private to core

**Reason**: `quant/core/_utils.py` is deleted along with the engine in the
`strategy-owning-run` change. Its last remaining helpers are re-homed:
`tick_dispatch_ns`/`set_tick_dispatch_ns` → `quant/live/utils.py` (monitor
dispatch-jitter contextvar), `_trim_incomplete_daily_bar` →
`quant/data/_times.py` (backtest daily-closure trim). The requirement's
subject (a private core helpers module) no longer exists.

**Migration**: Import the re-homed helpers from their new homes
(`quant.live.utils`, `quant.data._times`). The durable boundary —
"shared helpers live in `quant.utils` leaf modules" and the AST-enforced
leaf test — continues to hold; `quant.core` itself shrinks to the
`StrategyBase` surface and surviving protocol re-exports.
