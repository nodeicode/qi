# Tasks

## 1. Data surface owns stream alignment

- [x] 1.1 Add `reconcile_streams(subscriptions)` + `stop_streams()` to
      `AlpacaDataHandler` (`quant/data/data_handler.py`), moving in the
      trader's `_AGG_INTERVALS` and the derive/diff/restart logic (symbol
      union, supported interval, active-stream state, restart-only-on-change).
      Verify: `rg "_AGG_INTERVALS|reconcile_streams|stop_streams" quant/src`
      shows the logic living under `data_handler.py`; the existing
      `test_aggregator` / `tests/data/ws` suites stay green.
- [x] 1.2 Add unit tests for `reconcile_streams`: symbol union from a
      subscription list, dedup (two subscriptions on the same symbol+cadence
      produce one stream), no-op when the basket is unchanged, restart when it
      changes, and idempotent `stop_streams` (all through a fake `BarSource`).
      Verify: the new tests pass; dedup is asserted at the stream-start level.
- [x] 1.3 Move `_broker_fill_resolver` into `LiveExecutionClient`
      (`quant/venue/live.py`) as its default resolver; the trader stops
      defining and injecting it.
      Verify: `rg "_broker_fill_resolver" quant/src` returns only the venue
      client; the offline-stub fallback (no status string → full fill) is
      covered by a unit test in `quant/tests/live/unit/test_live_venue_client.py`.

## 2. Trader slims to orchestration

- [x] 2.1 Move `_declared_subscriptions` to `strategy_loader.py` and re-point
      the trader's call sites.
      Verify: `rg "_declared_subscriptions" quant/src` shows the definition in
      `strategy_loader.py` and the trader importing it; `test_strategy_loader`
      stays green.
- [x] 2.2 Slim `UnifiedTrader`: delete `_desired_bar_stream`,
      `_reconcile_bar_stream`, `_stop_bar_stream`, `_AGG_INTERVALS`, and
      `_broker_fill_resolver`; call `data_handler.reconcile_streams(...)` at
      startup (before warmup) and after config change, and
      `data_handler.stop_streams()` at shutdown (run-finally + KeyboardInterrupt).
      Verify: `git diff --stat` shows `trader.py` shrinking by ~95 lines; the
      trader has no stream-basket derivation or broker parsing of its own.
- [x] 2.3 Update live-trader test mocks (_apply_config_update, trader_core,
      broker_trader_parity, trader_e2e_flow) that reference the removed
      internals; keep them green.
      Verify: `uv run pytest quant/tests/live -q` passes.

## 3. Full gate

- [x] 3.1 Run the full suite and the type/lint gates: `uv run test`,
      `uv run ruff check .`, `uv run ruff format .`, `uv run ty check`.
      Verify: all four exit 0; the broker-backed trader parity test and the
      backtest goldens re-pin **byte-identical** (no behavioral delta), and CI
      would pass.

## Workflow follow-up

- Archive the change with `openspec archive --change live-data-surface` and
  sync the delta specs into `openspec/specs/`.
- Commit conventionally: a `refactor(live)` commit for the relocation and a
  `docs(openspec)` commit for the archived change; open a PR against `main`.
