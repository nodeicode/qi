# Proposal

## Why

The strategy-driven rewrite landed, but five requirements left in the main
specs still name surfaces the rewrite deleted: the `GateBySession` node, the
typed `Events` surface (`Events.bars(symbol)`), the `ExitIntent` type and the
`exit_to_order`/`SubmitDecisionsNode` translation machinery, the
`quant/backtest/executors/*` paths, and the engine-era "signal/manage/sizing
spans" and "decision transcript" vocabulary.

## What changes

Six requirements across four capabilities are re-expressed on the shipped
surface without renaming, preserving every existing scenario name:

- `decision-engine` — "Session gate authority is pinned", "Typed decision
  seam", "Decisions are orders only", "Parity telemetry neutrality";
- `strategy-authoring` — "Venue is the order seam";
- `execution` — "Orders carry a passive add-on channel" (transcript → record);
- `quant-boundary` — "Shared helpers live in quant.utils leaf modules"
  (executors paths repointed).

## Notes

Wording-only; normative force is unchanged.
