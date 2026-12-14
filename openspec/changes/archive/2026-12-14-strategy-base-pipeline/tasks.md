# Tasks

Implement against the specs in `openspec/changes/strategy-base-pipeline/specs/`
and design.md D1–D7. Each group lands its own tests; the decision pipeline is
the one artifact backtest and live share.

## 1. StrategyBase — the one pipeline

- [x] 1.1 `quant/core/strategy.py`: `StrategyBase` with `fetch` (async
      generator), `decide(data, portfolio) -> list[Order]`, `run(venue)` and
      `Delivered(data, now, cadence)`; construction validates
      fetch/decide/config/venue naming what is missing.
- [x] 1.2 `_dispatch` per frame: session gate (`_session_allows`, daily-cadence
      bypass) → venue portfolio snapshot (`_portfolio_view`) → `decide` inside
      the `DECIDE` span → typed-`Order` submission via the venue execution
      client → deterministic `{now, decisions, fills}` record.
- [x] 1.3 `_emit_record` streams each record to the emit hook instantly with a
      wall-clock `ts` on the event only (never on the record).

## 2. Engine / node-pipeline deletion

- [x] 2.1 Delete `quant/core/engine.py`, `quant/core/nodes.py`,
      `StrategyProtocol` (keep re-exported protocols) and engine-era config
      fields (`node_bodies`, `data_adapters`).

## 3. Venue data surface

- [x] 3.1 `BaseVenue.get_data` proxies to the venue-owned handler; natural
      `subscribe`/`get_quote` surface and `Settled*` item types are additive
      only (shipped subscription seam unchanged).

## 4. Backtester collapse

- [x] 4.1 `Backtester.run_backtest()` = one `asyncio.run(strategy.run(venue,
      run_start=...))` over the seeded handler; `run_start` trims delivery to
      the run window; forced close + metrics preserved.

## 5. Live trader restructure

- [x] 5.1 `UnifiedTrader` supervises one `asyncio.run(strategy.run(venue,
      stop=...))` per strategy worker; one venue per declared id; config poll
      in the supervisor loop only.
- [x] 5.2 Remove the supervisor heartbeat emit (nothing observable was
      exported).

## 6. Real-time OTel logs lane

- [x] 6.1 `quant/live/monitor/logs.py`: `install(*loggers)` (one in-repo
      `logging.Handler` bridge) and `emit(event)` (structured row → OTel log
      record, primitives as attributes, compact-JSON body); no-op without the
      `quant[otel]` extra.
- [x] 6.2 `emit.py` routes the closed `decision` kind to the logs lane; the
      trader bridges its logger and the strategies' parent logger at boot.

## 7. One strategy type

- [x] 7.1 Fold `quant/strategies/base.py::Strategy` into `StrategyBase`;
      re-point strategies/tests/docs imports.
- [x] 7.2 Delete `LiveStrategyProtocol`; `load_strategies` returns
      `list[StrategyBase]` and documents the stamped identity
      (`name`/`env`/`client_name`) in its docstring.

## 8. Determinism and goldens

- [x] 8.1 Re-pin two-process golden replay, golden regression, and
      backtest/live parity suites on `strategy.records`.
- [x] 8.2 Verify `equity_curve`/`final_equity`/trade rows stay byte-identical
      for the reference strategy.

## 9. Docs and spec sync

- [x] 9.1 Update `docs/extensibility.md` recipes (fetch-driven add-a-strategy,
      schedule-in-fetch, custom frames) — runnable blocks verified.
- [x] 9.2 Align `docs/architecture.md`, `agents/decision-engine.md`,
      `agents/live-trading.md`, `docs/whitepaper-backtest-live-drift.md`,
      `docs/evaluation-methodology.md`, `AGENTS.md`, `README.md` with the
      `StrategyBase` surface.
- [x] 9.3 Sync the delta specs (this change) into the main specs and archive.
