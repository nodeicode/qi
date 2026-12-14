# Proposal

## Why

The engine-as-orchestrator model (`TradingEngine` with the node pipeline,
`process_strategy` / `warmup`, per-subscription buffers, a typed `Events`
surface, and a transcript) split a strategy's intent across engine nodes,
config maps, and signal tables, and made the shared pipeline hard to reason
about. It also kept the decision cadence in the engine while the strategy owned
the intent. The strategy-driven rewrite makes the strategy itself the pipeline:
one class a reader can review end to end, byte-for-byte identical in backtest
and live.

## What changes

- `quant/core/strategy.py` becomes the one pipeline: `StrategyBase` owns
  `fetch` (an async generator — the data entry, reading through the venue),
  `decide` (the single author body), and `run` (dispatch per delivered frame:
  session gate → venue portfolio snapshot → author body → typed-`Order`
  submission → deterministic record, streamed to the monitor instantly).
- The engine, the node pipeline, `StrategyProtocol`, and the engine-era
  config fields (`node_bodies`, `data_adapters`) are deleted.
- The venue is the only environment seam (session calendar + data source +
  execution client); `BaseVenue.get_data(subscription, …)` proxies to the
  venue-owned handler.
- `Backtester` collapses to one `asyncio.run(strategy.run(venue, run_start))`
  over the seeded handler; `run_start` trims delivery to the run window.
- `UnifiedTrader` supervises one `asyncio.run(strategy.run(venue, stop))` per
  strategy in its own worker thread; the dead supervisor heartbeat is removed.
- Real-time telemetry is expanded: per-frame decision records and bridged
  stdlib log lines ship as OpenTelemetry log records the instant they are
  generated (metrics carry timings; a new logs lane carries records).
- `quant/strategies/base.py::Strategy` is folded into `StrategyBase`
  (one strategy type, no duplicated declarations); `LiveStrategyProtocol`
  (loader-stamped identity nobody read statically) is deleted.

## Notes

- Determinism is load-bearing: two-process golden replay and golden regression
  pin `strategy.records` (`{now, decisions, fills}`, no wall clock).
- The data layer is untouched outside the additive `Settled*` item types and
  the natural `get_data`/`subscribe` surface on the venue.

## Out of scope

No 9th primitive; no change to config backends, portfolio/position accounting,
or the quote/FRED handlers beyond the additive settled-item types.
