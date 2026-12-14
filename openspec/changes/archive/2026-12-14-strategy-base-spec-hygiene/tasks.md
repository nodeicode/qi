# Tasks

Wording-only spec hygiene on top of the `strategy-base-pipeline` archive.

- [x] 1.1 Re-frame `decision-engine` "End-to-end parity proof (declarative
      capstone)" around `StrategyBase.run` through the two venues, keeping its
      four scenario names.
- [x] 1.2 Re-word `strategy-sdk` "Strategy execution protocol" (validation on
      `StrategyBase.__init__`) and fix the "Config validation" scenario that
      constructed a `TradingEngine`.
- [x] 1.3 Re-frame `execution` "Venue resolved from the strategy declaration"
      and "Parity contract" to the `StrategyBase.run` path.
- [x] 1.4 Update `quant-boundary` public-home and protocol-home requirements to
      the current types; stop naming deleted `TradingEngine` /
      `StrategyProtocol` / `ExecutorProtocol`.
- [x] 1.5 Correct the `strategy-authoring` purpose paragraph (free prose) to
      the one `StrategyBase.run` call chain.
- [x] 1.6 Validate and archive the change.
