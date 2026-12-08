# Proposal

## Why

`UnifiedTrader` (925 lines) carries bespoke orchestration that belongs to the
data and execution seams: it hand-derives the live bar-stream basket
(`_desired_bar_stream` / `_reconcile_bar_stream` / `_stop_bar_stream` /
`_AGG_INTERVALS`), and it defines the broker order-status → `FillReport`
parser (`_broker_fill_resolver`) that the venue's execution client should own.
The live path should follow the same `DataSourceProtocol` seam as backtest:
the data source is constructed with the strategy declarations and keeps its
own websocket stream aligned with the union of declared subscriptions, so the
trader becomes a thin loop instead of re-implementing stream control.

## What Changes

- **Stream lifecycle moves into the data source.** The trader's three
  bespoke stream methods collapse into one `AlpacaDataHandler.reconcile_streams(subscriptions)`
  plus `stop_streams()`: the handler derives `(symbols, interval)` from the
  declared `Subscription`s, diffs against the active delayed-SIP stream, and
  restarts only when the basket actually changes. Symbol-level dedup is the
  aggregator's own keying (`(ticker, interval, adjustment)`), so N strategies
  on the same symbol+cadence share one store bucket and one ws subscription.
- **Broker fill reconciliation moves into `LiveExecutionClient`**
  (`quant/venue/live.py`): the order-status → `FillReport` parsing becomes the
  venue client's default resolver; the trader no longer defines or injects it.
- **Subscription-union helper moves to `strategy_loader.py`**: the
  `_declared_subscriptions` reader relocates beside the loading logic it
  serves.
- **`UnifiedTrader` slims (~95 lines):** it keeps config-backend selection,
  strategy loading, engine wiring, venue/execution-client construction, state
  persistence via the existing `live/utils` helpers, warmup, and the run /
  main loop. It gains two calls — `data_handler.reconcile_streams(subs)` at
  startup and after config change, `data_handler.stop_streams()` on shutdown.
- **No engine / backtest / parity change.** Behavior is preserved exactly
  (fills, transcripts, goldens byte-identical); only ownership moves.

## Capabilities

### New Capabilities
None — no new durable behavior surface is created.

### Modified Capabilities
- `data-access`: the live data source requirement gains the stream-lifecycle
  contract — the live data source MUST keep its websocket stream aligned with
  the declared subscription union (symbol-deduplicated, restart only when the
  basket changes), rather than the live loop owning that reconciliation.
- `execution`: the live-order reconciliation requirement gains the
  broker-fill-parse ownership contract — the venue's execution client MUST own
  the order-status → `FillReport` reconciliation; the live loop MUST NOT carry
  broker parsing.

## Impact

- `quant/src/quant/live/trader.py` — removes `_desired_bar_stream`,
  `_reconcile_bar_stream`, `_stop_bar_stream`, `_AGG_INTERVALS`,
  `_broker_fill_resolver`, `_declared_subscriptions`; wires
  `reconcile_streams`/`stop_streams` calls.
- `quant/src/quant/data/data_handler.py` — gains `reconcile_streams` /
  `stop_streams` (moves `_AGG_INTERVALS` + the derive/diff/restart logic).
- `quant/src/quant/venue/live.py` — `LiveExecutionClient` gains the default
  broker fill resolver.
- `quant/src/quant/live/strategy_loader.py` — gains `declared_subscriptions`.
- Tests — `tests/live/*` mock surfaces updated for the new calls; new unit
  tests for `reconcile_streams` (dedup, no-op on unchanged basket, idempotent
  stop) and the moved resolver.
- Docs — `agents/data-access.md` / `agents/decision-engine.md` stream-ownership
  notes refreshed.
