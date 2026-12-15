# Design

## D1 — Requirements keep their titles, wording loses the deleted vocabulary

Five surviving requirements are re-expressed around the shipped surface
without renaming them, so spec history stays traceable: MODIFIED blocks keep
the existing scenario names and rewrite content to `StrategyBase.run` / the
venue seam / the current type homes. Deleted engine-era types
(`TradingEngine`, `StrategyProtocol`, `ExecutorProtocol`) appear nowhere as
existing homes.

## D2 — Free prose is corrected in place

The `strategy-authoring` purpose paragraph (the "collapsed post-change call
chain") is prose, not a requirement, so it is corrected directly in the main
spec rather than through a requirement delta.

## D1 covers scope

No behavioral requirement changes: the parity capstone, config validation,
execution seam, and import boundary keep their normative force, only their
vocabulary is aligned with the strategy-driven model.
