# Proposal

## Why

The `strategy-base-pipeline` archive rewrote the capability requirements whose
content changed, but a handful of requirements whose *subject* survived only
still frame it with the deleted engine-era vocabulary (`TradingEngine`,
`process_strategy`, `ExecutorRouter`, `StrategyProtocol`). Left as-is they
point readers at modules that no longer exist.

## What changes

Small, wording-only alignments on five requirements across four capabilities
(parity capstone, config validation, execution venue/parity, quant-boundary
type homes), plus one stale purpose paragraph in `strategy-authoring`:

- `decision-engine` — "End-to-end parity proof (declarative capstone)" now
  drives `StrategyBase.run` through the two venues instead of
  `TradingEngine.process_strategy`/`ExecutorRouter`.
- `strategy-sdk` — "Strategy execution protocol" reworded so validation lives
  on `StrategyBase.__init__`; "Config validation" scenario constructs a
  `StrategyBase`, not a `TradingEngine`.
- `execution` — "Venue resolved from the strategy declaration" / "Parity
  contract" name `StrategyBase.run` as the sole path.
- `quant-boundary` — the public-home and protocol-home requirements name the
  current types (`StrategyBase`, `DataHandlerProtocol`/`PositionDict`) and stop
  naming deleted ones (`TradingEngine`, `StrategyProtocol`,
  `ExecutorProtocol`).

## Notes

No behavior changes; pure spec hygiene so the spec set matches the shipped
code. The `strategy-authoring` purpose paragraph is free prose and is corrected
directly in the main spec.
