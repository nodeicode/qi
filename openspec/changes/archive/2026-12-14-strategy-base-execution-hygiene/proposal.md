# Proposal

## Why

`execution`'s "Backtest fills" requirement still cites the deleted executor
machinery (`ExecutorRouter`/`EquityExecutor`/`BacktestExecContext` under
`quant/backtest/executors/*`), and the spec's purpose paragraph describes the
deleted `ExecutorProtocol` executor architecture. Both point readers at code
that no longer exists.

## What changes

One requirement reworded so its normative content (fills simulated in the
backtest venue's execution client, priced on closed tradable bars, gated,
run-ledger recording, end-of-run force-close) stands without the executor
names, plus the purpose paragraph corrected in place to the single venue
execution-client seam.

## Notes

Wording-only; no behavior change.
