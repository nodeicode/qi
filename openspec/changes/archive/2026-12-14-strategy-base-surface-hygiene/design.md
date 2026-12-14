# Design

## D1 — Same titles, shipped vocabulary

Every requirement keeps its name (spec history stays traceable) and its full
scenario set; only the body and scenario detail move to the
`StrategyBase.run`/`Delivered`/typed-`Order`/venue-client model.

## D2 — Deleted machinery is named only as absent

`GateBySession`, `Events.bars`, `ExitIntent`, `exit_to_order`,
`SubmitDecisionsNode`, and `quant/backtest/executors/*` appear only as things
that do not exist; nothing normative depends on them.
