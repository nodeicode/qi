# Proposal

## Why

The author seam currently returns `list[Order | ExitIntent]`, and
`ExitIntent` is transcribed by the engine into a closing `Order` at the
position's **full** quantity — so the SDK has exactly two decision shapes:
"add" or "close everything". There is **no typed expression for a partial
reduce** (scaling a position down by half, trimming risk), and the engine
maintains a whole translation layer (`exit_to_order`, `_instrument_for`,
`_exit_record`, the `isinstance` dispatch in `SubmitDecisionsNode`,
plus a duplicated `_exit_to_order` method on both `TradingEngine` and the
node) solely because exits are modeled as their own type instead of as
orders.

Meanwhile the portfolio is already an order book underneath: every venue
client submits a plain `Order` and applies its `Fill` through
`Portfolio.apply_fill` → `Position.apply`, which reconciles same-direction
fills as adjusts, opposing fills as reduces/closes/flips, and re-applies
residuals. The reconciling machinery already exists — only the author
surface and the engine's translator force the full-close-only shape.

## What Changes

- **`decide(events, portfolio) -> list[Order]`** — one type, no union, no
  `Any` on the seam. An exit/reduce is an ordinary `Order` with the
  opposite side and the author-chosen quantity; the reason rides the
  Order's existing `tag` field.
- **Partial reduce becomes first-class.** The author reads
  `portfolio.open_positions()` and sizes the closing order at any fraction
  of the open quantity — impossible today, trivially expressible tomorrow.
- **Delete the translation layer.** `ExitIntent`, `exit_to_order`,
  `_instrument_for`, `_exit_record`, the `isinstance` dispatch in
  `SubmitDecisionsNode`, and both `_exit_to_order` methods are removed;
  `SubmitDecisionsNode` submits every decision item as-is (no branching).
- **Portfolio as the single reconciler.** The order book already reconciles
  fills into positions; the change closes the loop by making the author
  emit the reduce order directly, so "portfolio" and "order book" become
  the same concept on the decision path.
- **Typing goal completed.** Dropping the union removes the last
  `Order | ExitIntent` and `any`-shaped spots on the decision seam, matching
  the "very few or no optionals/`| None`" contract from the node-pipeline
  change this builds on.

## Capabilities

### New Capabilities

None — this reshapes the existing decision seam and authoring surface.

### Modified Capabilities

- `decision-engine`: requirements change — the author body returns
  `list[Order]` only; `SubmitDecisionsNode` submits every item as-is; the
  exit translation layer and `ExitIntent` are removed; partial reduces are
  expressed as orders and reconciled by the portfolio.
- `strategy-authoring`: requirements change — `decide` returns `list[Order]`;
  exiting/reducing a position is building the opposite-side `Order` sized by
  the author from `portfolio.open_positions()`; `ExitIntent` no longer
  exists on the author surface.

## Impact

- `quant/src/quant/core/nodes.py` — `SubmitDecisionsNode` submits Orders
  as-is; delete `exit_to_order`/`_instrument_for`/`_exit_to_order`;
  `DecideOutput`/`SubmitInput` become `list[Order]`.
- `quant/src/quant/core/engine.py` — delete `_exit_to_order` (the duplicate
  wrapper), remove the defunct `ExitIntent` imports.
- `quant/src/quant/strategies/base.py` — delete the `ExitIntent` dataclass;
  `Strategy.decide -> list[Order]`.
- `quant/src/quant/core/protocols.py` — `decide -> list[Order]`.
- `quant/src/quant/strategies/example_equity/strategy.py`,
  `quant/tests/backtest/golden_fixtures.py` — author bodies build closing
  orders from `portfolio.open_positions()` instead of returning
  `ExitIntent`.
- Tests: new partial-reduce test (impossible before), updated
  determinism/parity goldens, `test_node_topology` seam types.
- Docs: `quant/src/quant/core/README.md`, `quant/src/quant/strategies/README.md`,
  `docs/extensibility.md`, `agents/decision-engine.md`, `agents/strategy-sdk.md`.

## Status

**Stashed for later** — captured as a planned follow-up to the archivable
node-pipeline change (`engine-node-pipeline`); intentionally not implemented
yet.
