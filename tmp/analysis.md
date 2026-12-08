# Qi Lean-Engine — Structure, Readability & Extensibility Audit (working doc)

Branch tracking this work: `lean/analysis-doc` (pure-code hygiene; no OpenSpec change).

**Audit date:** 2025-08 (snapshot of `quant/src/quant`, 80 `.py` files, ~12.3k LOC).

**Reference standard:** `quant/data/cache/core.py` (988 LOC) is the bar every file is
measured against. Its anatomy:

- **Module docstring states *what* and *why*** (not a restatement of the class name).
- **All knobs hoisted as `_UPPER_CASE` constants at the top**, each with a one-line
  "why this value".
- **`# ---- section` dividers** that mirror the object's lifecycle.
- **Composite plumbing is typed** — `NamedTuple`/dataclass, never `Any`-tuples.
- **Every comment is self-contained**: what + why on the line, zero plan/spec/task
  references, zero legacy-schema archaeology.
- **Small single-purpose methods**; concurrency reasoning documented where it lives.
- **Failures are explicit** — misses return `covered=False`, never partial/empty-as-hit.

**Scope rules honored:** none of the recommendations touch the invariants
(one pipeline, adjusted-bar-only signals, bar-driven scheduling, determinism, import
layering). Every P0/P1 change is expected to keep the determinism/golden replay tests
and `test_import_layering.py` green.

---

## 0. Table of contents

1. Tree-wide verdict
2. Per-primitive deep drill (atomicity, extensibility, robustness)
3. Per-subsystem findings (D / L / B tables)
4. Cross-cutting issues (duplicate registries, import side-effects, hygiene drift)
5. Recipe requirement: sector-universe rebalancing (turnover / trade-history / tax context)
6. Prioritized punch list (P0 / P1 / P2)
7. Implementation notes & verification

---

## 1. Tree-wide verdict

~2/3 of the tree already meets the reference standard:
`data/ws/*`, `data/cache/*`, `config/*`, `instruments/*`, `portfolio/*`, `utils/*`,
`observability.py`, `order.py`, `venue/live.py`, `strategies/example_equity`,
`core/engine.py`, `core/nodes.py`.

The other third predates the rebuild and carries most of the fluff, assumptions, and
structural debt — **3 files = 2,530 LOC (~21% of the tree)** in a different style:

| File | LOC | Style gap |
|---|---|---|
| `data/data_handler.py` | 1196 | no module docstring; 5-in-1 monolith; 4 dup client blocks |
| `live/trader.py` | 926 | module-import side effects; IC dead code; GC experiment; always-`[]` return |
| `backtest/base_backtest.py` | 408 | no docstring; legacy string-heuristic MTM; pass-through subclass |

Severity keys used throughout:

- **P0** — removes an assumption or dead weight; required to clear the exemplar bar.
- **P1** — real quality/atomicity/extensibility gap.
- **P2** — polish (small, mechanical).

---

## 2. Per-primitive deep drill (the 8 counted primitives)

Closed, counted set per `docs/primitives.md`: venue, portfolio, position, instrument,
observability, config, data, engine.

### 2.1 `data` — FAILS atomicity (the least atomic primitive)

`AlpacaDataHandler` is 5+ responsibilities in one class: env/.env import side-effect,
4 broker TradingClients, stock+option market-data clients, rate limiter, MemBars fast
path, Arrow cache facade, dual-provider (Alpaca/Databento) fetch, ws stream lifecycle,
options reference data.

**Proposed split (P1-8):**
```
quant/data/
  providers/alpaca.py     REST fetch + interval mapping + rate limit   (thin)
  providers/databento.py  schema + resample; dataset resolved per venue
  mem.py                  MemBars fast path (or keep under ws/)
  handler.py              thin orchestrator: StockDataCache + providers + ws
```
Keep `get_data(subscription)` seam and canonical `BARS_COLUMNS` contract identical;
golden/determinism tests prove parity.

Key findings: D1–D11 below.

### 2.2 `portfolio` + `position` — pass, with legacy-schema debt

- Clean fill-driven state machine; `_ReadOnlyPortfolio` injection is the right seam.
- Debt: `Position.to_position_dict()` emits ~10 legacy-only keys with constant defaults
  (`EntryBasePrice==EntryPrice`, `StopLoss:None`, `UseTrail:False`, `MaxHoldTime:0`,
  `UnderlyingEntryPrice`, …) on every record. Two parallel serializers now exist
  (`to/from_position_dict` + `_snapshot/_from_snapshot`). (P2)
- Recipe gap (see §5): the injected read-only portfolio does **not** expose trade
  history, turnover, or tax-lot context to `decide`.

### 2.3 `instrument` — clean base, but the closed set is enumerated 3× (P1-12)

Same instrument set lives as three independent maps that must be kept in sync:
- `instruments/_registry.py::_REGISTRY` (name → class)
- `order.py::_INSTRUMENT_CLASSES` (schema rebuild)
- `portfolio/base.py::_INSTRUMENT_FOR_ASSET` (asset-type → builder)

Adding an asset class touches all three (plus order.py imports). Replace with one
resolver the others delegate to. Also `equity_instruments_from_config` docstring still
refers to removed `BaseStrategyConfig.TICKERS` (P2 stale-ref).

### 2.4 `venue` — clean; misleading comment + dup defaults (P1-15, P2)

- `venue/base.py:39-44` comment mislabels fallback hours as "13:30-20:00 ET" but the
  code compares UTC wall (`to_utc_naive`). Fix ownership/comment; unify default-hour
  literals duplicated in `venue/base.py`, `venue/backtest.py::BacktestVenue.__init__`,
  and `live/market_schedule.py`.
- `venue/backtest.py::BacktestExecutionClient` — 15-param ctor, unused `df_signals` /
  `df_manage_1m` / `collateral_in_use`, legacy duck surface still documented (P0-7).

### 2.5 `observability` — meets the standard

Clean; nits only: `live/monitor/emit.py` exports `ns()`/`wall_ns()` with no callers;
`live/monitor/__init__.py` calls itself "Async" and re-exports unused `emit_event` (P2).

### 2.6 `config` — meets the standard

Clean. Nit: `ConfigSync.validate` is a dead static wrapper (P0-1). `trader` reaches
`ConfigSource` privates (`_path`/`_key`/`_env`) — add a `present()` method (P1-11).

### 2.7 `engine` — clean; small nits

- `nodes.BUFFER_MAXLEN=64` and `engine._BUFFER_MAXLEN=64` duplicate the same limit (P2-17).
- `engine._fill_record` uses defensive `getattr(fill, "qty", …)` on a known frozen
  dataclass (P2).
- `engine.process_strategy`: `cadence = due[0].cadence if hasattr(...) else "1h"` — the
  `"1h"` fallback assumes away a typed field (P2).
- `nodes.PipelineNodes.by_name` rebuilds a dict per call → module constant (P2-18).

---

## 3. Per-subsystem findings

### 3.1 `data/`

| id | Sev | Finding |
|---|---|---|
| D1 | P0 | No module docstring in `data_handler.py`; stray `# Alpaca-py imports` comment |
| D2 | P0 | `__init__` builds 4 near-identical TradingClient blocks — loop over a `(name, env_key, env_secret, paper)` table |
| D3 | P0 | **Hard-coded assumption:** Databento dataset always `"XNAS.ITCH"` regardless of ticker/exchange |
| D4 | P0 | Column-rename dict duplicated 6× in tree — one module-level `_REBAR_RENAME` |
| D5 | P0 | `AlpacaDataHandler` monolith — see §2.1 split |
| D6 | P1 | `get_historical_data` ~350-line method, 3 nested paths — extract `_serve_from_mem` / `_repair_gaps` / `_assemble_parts` |
| D7 | P1 | Cross-class private reach: `self._bar_worker._settle` from handler |
| D8 | P1 | `assert _cov0 is not None … # has()` used as flow control |
| D9 | P1 | Legacy shipped duck API (`get_historical_data`, `register_client`, `get_option_expirations`) coexists with typed `get_data`; Google-style `Args:` docstrings |
| D10 | P2 | `warnings.simplefilter("ignore")` blanket-suppresses Databento warnings |
| D11 | P2 | `_fetch_from_databento` invents missing OHLCV columns as `0.0` |
| D12 | P2 | `synthetic_data_handler`: `use_cache=True` accepted & silently ignored (no rationale comment) |
| D13 | P1 | `cache/stock.py::get_coverage` reaches `_engine._connect()`/`_key_id()` privates — add public coverage method to `ArrowIpcCache` |
| D14 | P0 | `StockCacheStats.by_ticker` is an always-empty stub (implement or delete) |
| D15 | P2 | `StockDataCache(verbose=…)` stored, never used |
| D16 | P2 | Empty legacy dir `data/cache/data_cache/` |

### 3.2 `live/`

| id | Sev | Finding |
|---|---|---|
| L1 | P0 | **Module-import side effects:** `import quant.live.trader` → `setup_logging()` writes `trader.log` handlers in CWD, clears shared loggers, `atexit(cleanup)`→`logging.shutdown()` |
| L2 | P0 | **`_cleanup_expired_positions` is IC dead code** (filters `AssetType=="IC"`+`Expiration`) but `utils/positions.py` & `live/protocols.py` say IC was trimmed — docs/code contradict |
| L3 | P0 | GC-pause A/B experiment left in hot path (`GC_PAUSE_HOTPATH` + `suspend_gc`); its own comment admits "neutral-to-worse" |
| L4 | P1 | `process_strategy` always returns `[]`, callers ignore — dead return contract |
| L5 | P1 | `_config_backend_present` reaches source privates (`_path`/`_key`/`_env`) with `cast()` |
| L6 | P1 | Hard-coded shapes as assumptions: `<base>_<client>` name parse, `STATE_FILE="trader_state.json"` in CWD, `_PROD_CLIENTS={"prod"}` re-encodes handler client keys |
| L7 | P0 | `market_schedule.py`: no module docstring; defaults `time(13,30)/time(20,0)` 3rd duplication; `wait_for_market_open()` has no callers |
| L8 | P2 | `live/utils.py`: no module docstring; `setup_logging` `_EngineNameFilter` record mutation |
| L9 | P2 | `live/protocols.py:56` docstring references nonexistent `engine.build_position` |
| L10 | P2 | `monitor/emit.py` unused `ns()`/`wall_ns()`; `monitor/__init__` "Async" misnomer + unused `emit_event` |

### 3.3 `backtest/`

| id | Sev | Finding |
|---|---|---|
| B1 | P0 | No module docstring in `base_backtest.py`, `backtest/utils.py`; stub class docstring |
| B2 | P0 | **Heuristic direction-inference in equity curve:** `is_short` via string-matching `Signal` for `"PUT"`/`"SHORT"` + magic `t_type` — contradicts typed-Orders invariant |
| B3 | P0 | `Backtester.compute_equity_curve` / `calculate_performance_metrics` are empty pass-throughs to `super()` |
| B4 | P1 | `BacktestExecutionClient.__init__` 15 params; unused `df_signals`/`df_manage_1m`; backtester passes same frame twice + `collateral_in_use` never set |
| B5 | P1 | `verbose` logging sniffs `formatter._fmt` |
| B6 | P1 | `backtest_data_handler._frame_for_interval` legacy fallback is dead path (empty frames/intervals) |
| B7 | P2 | `backtest/utils.py`: `Annual_Return==CAGR` dup; `trades_df` dual shape; hard-coded `"Confidence":0.0` |

### 3.4 Core readability / hygiene drift

| id | Sev | Finding |
|---|---|---|
| H1 | P1 | 46 backtick spec refs (`spec \`decision-engine\``…) across ~20 files; `cache/core.py` has zero |
| H2 | P2 | Stale refs: `engine.build_position`, `BaseStrategyConfig.TICKERS`; duplicated "3-method contract gone" sentences in `strategies/base.py` & `instruments/base.py` |
| H3 | P2 | `core/protocols.py` trailing duplicate comments about one re-export |
| H4 | P2 | `aggregator.py`: `_MEM_COLS = _MEM_COLS` self-rebind; `subscribe()` eagerly allocates 64K×6 arrays while docstring claims lazy |
| H5 | P1 | `market_schedule.py` duplicates venue calendar logic (`AlpacaCalendar` / `BaseVenue`) |
| H6 | P2 | `strategies/risk.py` dual config spellings + legacy sentinels (`-1`/`999`); `StrategyConfig` alias; unused `size_futures_margin`; `tradable_close(frame)` only serves `tradable_close_at` |

---

## 4. Cross-cutting issues

- **Duplicate instrument enumeration ×3** → single resolver (P1-12).
- **Interval vocabulary defined 3–4×** (`INTERVAL_MINUTES`/`INTERVAL_ALIASES` in
  `utils/time.py`; `_INTRADAY_MINUTE`/`_INTRADAY_HOUR`; `data_handler._INTRADAY_INTERVALS`)
  → canonical cadence table (P1-13).
- **`utils/time._interval_timedelta`** silently falls back to 60-min on unparseable input —
  the exact assumed-default the lean directive targets; make it raise (P1-13).
- **Import side-effects** in `live/trader.py` (L1) and dotenv load at module import in
  `data_handler.py`.
- **Stale / dead inventory** (P0-1): trader IC cleanup, `wait_for_market_open`,
  `ConfigSync.validate`, `monitor.emit.ns/wall_ns`, `size_futures_margin`,
  `monitor/__init__.emit_event`.

---

## 5. Recipe requirement (extensibility): sector-universe rebalancing

Q1 must support, within equity, a strategy that: **ingests a whole sector's data →
passes all of it into `decide` alongside a portfolio of many positions → and makes
trades using turnover, trade history, and tax-advantage context.**

### What already supports this

- **Sector ingest surface exists:** `ServingData`'s adapter seam
  (`config.data_adapters` → `quant.core.nodes.DataAdapter`) returns arbitrary
  feed frames read via `events.data(feed)`. A sector universe is a *concept*
  (composed over `bars` per membership), **not** a 9th primitive (per AGENTS.md §5).
  A strategy adapter can fetch a sector frame and hand it to `decide`.
- **Multi-position portfolio is native:** `Portfolio.open_positions(strategy_name)`
  and the injected read-only view already give `decide` every open position.
- **Cadence/bar-driven gating is already the scheduling model** — a single
  subscription driving the whole sector keeps determinism.

### What is missing (atomicity/read-only surface gaps)

1. **Trade history is not exposed to `decide`:** `_ReadOnlyPortfolio` exposes
   `closed_positions`/`realized_pnl` per position but not a per-strategy realized
   **trade ledger** (entries/exits, PnL, duration). `Portfolio._closed` holds the data
   but the view doesn't surface it in a decision-safe form.
2. **Turnover is not computed or surfaced.** Nothing computes churn per position /
   per strategy — a required input for the recipe.
3. **Tax-advantage context is absent by design** (v1 has no tax model). To support the
   recipe, `decide` needs at minimum *holding-duration / wash-rule proximity / realized-
   vs-unrealized* context. A **tax context is a concept**, not a primitive; expose the
   position facts (entry, realized pnl, holding duration per lot/position) and let the
   strategy build its own tax lens.

### Design consequence for the punch list

Add to P1: extend `_ReadOnlyPortfolio` (or an adapter-provided context) with a stable
**per-strategy realized trade-history + turnover view** (read-only), so the sector/
tax/turnover recipe is expressible by an author strategy without new core machinery.
Keep it read-only and derived from fills (preserves the fills-only Position invariant).
Example green-path (research shape):

```python
# events.data("sector") -> whole-sector frames (via a DataAdapter)
sector = events.data("sector")            # canonical bars for the sector universe
for sym in sector_members:
    # portfolio.open_positions(name) already returns every position;
    # a new read-only turnover/trade-history view feeds the decision
    churn = portfolio.turnover(period=...)
    held_days = position.holding_days   # entry-time based (tax-lot proximity)
```

---

## 6. Prioritized punch list

### P0 — remove assumptions & dead weight (behavior-neutral, test-guarded)

1. Delete dead code: `trader._cleanup_expired_positions` (+sites), `MarketSchedule.wait_for_market_open`,
   `ConfigSync.validate`, `monitor.emit.ns/wall_ns`, `size_futures_margin`,
   `monitor/__init__.emit_event`.
2. `AlpacaDataHandler.__init__`: one loop over `(name, env_key, env_secret, paper)` (−60 LOC).
3. One module-level `_REBAR_RENAME` for 6 duplicated column maps.
4. Move `setup_logging()` + `atexit` out of module import in `live/trader.py` (into `__main__`/ctor).
5. Remove always-`[]` return on `trader.process_strategy`; delete `Backtester` pass-throughs
   (collapse `BaseBacktester`/`Backtester` to one class).
6. Drop IC/string-heuristic direction logic in `base_backtest.compute_equity_curve`
   (derive from typed `Direction`).
7. Trim `BacktestExecutionClient` unused ctor params (`df_signals`, `df_manage_1m`,
   `collateral_in_use`) unless a conformance test pins them.

### P1 — reach the exemplar standard

8. **Split `AlpacaDataHandler`** (data primitive atomicity) into providers/mem/handler.
9. Extract 3 nested paths of `get_historical_data` into named private methods.
10. Public coverage envelope method on `ArrowIpcCache`; delete/implement `by_ticker` stub.
11. `ConfigSource.present()` so `trader._config_backend_present` drops private reach-ins.
12. Single instrument resolver (kill 3× enumeration).
13. Canonical cadence table in `utils/time`; `_interval_timedelta` raises on unknown.
14. Remove 46 inline `spec \`…\`` backticks (keep the facts).
15. Fix `DEFAULT_OPEN/CLOSE` comment (UTC); unify default-hour literals.
16. **Read-only trade-history + turnover view** on `_ReadOnlyPortfolio` for the sector/tax recipe (§5).

### P2 — polish (mechanical)

17. Single `BUFFER_MAXLEN` (nodes.py; engine imports it).
18. `nodes.by_name` dict → module constant.
19. Stale-doc cleanups (`build_position`, `TICKERS`, dup sentences, `core/protocols` tail).
20. Module docstrings for `base_backtest.py`, `backtest/utils.py`, `market_schedule.py`, `live/utils.py`.
21. Hygiene gate: lint/test pattern for `spec \`…\`` / plan-letter refs so drift is caught at review.

**Net effect estimate:** ~700–1,000 LOC removed; every primitive single-purpose; each
closure point (new asset class, provider, cadence, venue) touches exactly one seam.

---

## 6.5 PR status — branch `lean/analysis-doc`

**Done (conventional commits, suite green 666/84%):**

| Commit | Item | Scope |
|---|---|---|
| `570da9b` | P0-3 | hoist 6× bars-column rename map to `_BARS_RENAME` |
| `67b2bdf` | P0-2 | collapse AlpacaDataHandler client init to one `_BROKER_CLIENT_DEFS` loop |
| `0dbc4e1` | P0-4 | move trader logging/atexit out of module import |
| `77da675` | P0-1 | drop `wait_for_market_open`, monitor `emit_event` |
| `d8d2d60` | P1-15 | correct UTC fallback-hours comment; unify default hours |
| `a20cb05` | P0-5 | drop pass-through overrides; trader `process_strategy` → `None` |
| `8e32cb3` | P0-7 | trim unused `BacktestExecutionClient` ctor params |
| `f9ecbbd` | P1-10 | public `ArrowIpcCache.coverage_envelope`; drop `by_ticker` stub |
| `6c59e65` | P1-11 | `ConfigSource.present()`; drop trader private reach-ins |
| `ba83352` | P1-14 | remove backticked spec-name citations (comments/docstrings) |

**Correction vs. the original draft:** several items originally marked "dead code" are
**actively test-covered** and were correctly kept, not deleted:
`trader._cleanup_expired_positions` (IC purge, tested in `test_trader_core.py`),
`ConfigSync.validate` (`test_config.py`), `monitor.emit.ns/wall_ns`
(`test_monitor_emit.py`), `size_futures_margin` (`test_strategy_sizing.py`). The
analysis doc's earlier "dead code" claim overreached there.

**Deferred (why):**

- **P1-8 / P1-9 — split `AlpacaDataHandler` + extract `get_historical_data`** (the data
  primitive's atomicity). High structural risk against the live MemBars/REST path;
  needs its own focused PR with the split correctness reviewed. NOT folded into this
  hygiene PR.
- **P0-6 — MTM string/`t_type` direction heuristic** in `base_backtest` equity curve.
  Behavioral change to realized/unrealized math; golden tests are long-only so a
  change isn't proven safe for shorts. Needs a domain-confirmed rule.
- **P1-12 — single instrument-class resolver** (3× enumeration). Touches position/
  order round-trips; risk to goldens > value here.
- **P1-13 — `_interval_timedelta` raise-on-unknown; canonical cadence table.**
  Behavior change; verify all caller cadences first.
- **P1-16 — read-only trade-history + turnover view** for the sector/tax recipe.
  Requires an actual **fill ledger** on `Portfolio` (closed positions zero their
  exit/price facts today), i.e. a feature, not a hygiene change → follow-up PR.
  Ingest + multi-position have surfaces already (DataAdapter → `events.data`;
  `open_positions`); only turnover / trade-history / tax-lot context is missing.

## 7. Implementation notes & verification

- Work strictly on branch `lean/analysis-doc`; commit each P0/P1 item atomically with a
  focused message.
- **Verification per change:** `uv run test` (full suite), `uv run ruff check .` /
  `uv run ruff format .`, `uv run ty check`. Determinism + golden-replay and
  import-layering tests must stay green — they prove the "one pipeline / layering /
  determinism" invariants survive each refactor.
- For the D3 provider split and P1-8, mirror the conformance style in
  `quant/tests/extensions/test_conformance_*.py` (the backtest data surface)
  so the data primitive stays a verified port.
- Update `docs/primitives.md` only if a primitive *surface* changes (it should not —
  this audit is behavior-neutral and build-up-only).
- This doc lives at `tmp/analysis.md`; move to `docs/` only once the P0 list is closed
  (keep `tmp/` scratch out of the shipped README path).