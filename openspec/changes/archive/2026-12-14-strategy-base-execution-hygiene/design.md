# Design

## D1 — Backtest fills keeps its normative content

The requirement keeps all 8 normative clauses (simulation home, tradable
pricing, entry/exit timing, gates, run ledger, equity/metrics, forced close)
and drops only the executor-class historical references. Both existing
scenarios are preserved.

## D2 — Purpose prose corrected in place

The execution purpose paragraph is free prose; it is corrected directly in the
main spec to describe the single venue execution-client seam shared by both
environments.
