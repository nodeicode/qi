# Design — Live data surface ownership

## Context

See `proposal.md` — Why. The live path's data/order concerns are split across
the wrong owner: `UnifiedTrader` (925 lines) hand-derives the delayed-SIP
stream basket (`_desired_bar_stream` / `_reconcile_bar_stream` /
`_stop_bar_stream` / `_AGG_INTERVALS`) and defines the broker order-status →
`FillReport` parser (`_broker_fill_resolver`), while the objects that already
own those concerns — `AlpacaDataHandler` (owns `MemBarsAggregator`,
`BarWorker`, `start_bar_stream`/`stop_bar_stream`) and `LiveExecutionClient`
(owns `_place_and_reconcile` / `order_report`) — don't. This change relocates
the logic to its natural owner with zero behavioral delta; requirements live
in the change's `specs/`.

## Goals / Non-Goals

Goals:
- `AlpacaDataHandler` owns stream alignment: derive `(symbols, interval)`
  from the declared `Subscription` union, diff against the active
  delayed-SIP stream, restart only on basket change, stop idempotently.
- `LiveExecutionClient` owns broker fill reconciliation (moved resolver).
- `UnifiedTrader` slims to orchestration: config backend, strategy loading,
  engine wiring, venue/execution-client construction, state persistence,
  warmup, run/main loop.
- Behavior preserved: fills, transcripts, goldens byte-identical.

Non-Goals:
- Changing the `DataSourceProtocol` read seam (engine/backtest untouched).
- Changing stream tier selection (`feed`) semantics or the aggregator
  bucketing rules.
- Moving state persistence out of the trader (already delegated to the
  existing `quant/live/utils` helpers).
- Introducing new protocols, context-manager lifecycle, or shutdown-hook
  registries (deliberately folded out of scope).

## Decisions

### D1: One `reconcile_streams(subscriptions)` on the data handler

Move `_AGG_INTERVALS` and the derive/diff/restart logic from the trader into
`AlpacaDataHandler` as a single `reconcile_streams(subscriptions: list[Subscription])`
method (with the existing `stop_bar_stream` surfaced as `stop_streams()`).
Symbol dedup happens naturally: the aggregator is keyed by
`(ticker, interval, adjustment)`, so N strategies on the same symbol+cadence
share one store bucket, and the ws subscribes a symbol set — adding/removing
a strategy that leaves the basket unchanged is a no-op diff.

Alternatives considered:
- `AlpacaLiveHandler` subclass taking `config` — rejected: net-new class and
  constructor surface for what is a relocation; also would need a new
  `get_strategy` import in `quant/data` (banned by the import-layering test).
- Trader keeps reconcile but calls a protocol — rejected: `ManagedResource`
  protocol and hook registries were folded out of scope as over-engineering.

### D2: Resolver moves into `LiveExecutionClient`

Relocate `_broker_fill_resolver` (order-status dict → `FillReport` via
`get_order_by_id`) into `quant/venue/live.py` as the execution client's
default resolver. The trader stops defining the staticmethod and stops passing
`fill_resolver=` at construction.

### D3: Subscription-union helper moves to `strategy_loader.py`

Move `_declared_subscriptions` (the config-first subscription reader) into
`strategy_loader.py`, where the loading logic it serves already lives. The
trader calls it via a one-line import instead of owning the helper.

## Risks / Trade-offs

- **[Behavioral regression from the move]** → Byte-identical parity: the
  derive/diff/restart logic is moved verbatim; the trader's existing
  `_reconcile_bar_stream` call sites (startup, config change, shutdown) map
  one-to-one to `reconcile_streams`/`stop_streams`. The broker-backed parity
  test (`test_broker_trader_parity`) and golden fixtures pin this — review any
  diff.
- **[Trader tests patch the old surface]** → The live trader tests patch
  `quant.live.trader.AlpacaDataHandler` with `MagicMock`s; they exercise the
  same call shape through the mock, so only mock setup referencing the removed
  `_AGG_INTERVALS`/`_desired_bar_stream` needs updating (mechanical).
- **[Layering trap]** → The data handler stays strategy-agnostic: it takes
  `Subscription`s, never strategies; the loader keeps its sanctioned
  `get_strategy` import line. No new cross-leaf import is introduced.

## Migration Plan

1. Add `reconcile_streams` / `stop_streams` to `AlpacaDataHandler` (move the
   trader's derive/diff/restart logic in).
2. Move `_broker_fill_resolver` into `LiveExecutionClient`.
3. Move `_declared_subscriptions` to `strategy_loader.py` and re-point the
   trader.
4. Slim `UnifiedTrader`: delete the bespoke methods, add the thin calls.
5. Update live tests' mock setup; run the full suite (parity/goldens must be
   byte-identical).
6. Rollback: restore the trader's methods and the constructor wiring — the
   goldens are the gate.

## Open Questions

None — the relocation target was settled (data handler owns streams;
execution client owns broker parse; loader owns declaration reading) before
capture.
