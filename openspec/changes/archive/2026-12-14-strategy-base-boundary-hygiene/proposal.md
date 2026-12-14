# Proposal

## Why

Two `quant-boundary` requirements still cite deleted surfaces: the layering
bans name protocol types "re-exported from `quant.core.engine`" (a module that
no longer exists), and the `quant.core._utils` requirement's scenario points at
the deleted `quant/backtest/executors/ic.py` path.

## What changes

Both requirements are reworded against the shipped surface — protocol types
live in `quant.core.protocols` / their defining modules, and the IC-gate
scenario imports from `quant.utils.options` — preserving every existing
scenario name.

## Notes

Wording-only; the bans themselves are unchanged in effect.
