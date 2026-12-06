# Qi — DX Health Report & Roadmap

> Living document. State snapshot and prioritized DX roadmap for `main`.
> Update it whenever a task lands or a gate changes. Every file is measured
> against the exemplar: `quant/src/quant/data/cache/core.py`.

---

## Why we're stable (the baseline we protect)

`main` is green and deterministic, held by concrete gates:

1. **Deterministic CI.** The one flaky test (SQLite constructor race in
   `data/cache/core.py`) is fixed with a serialized catalog-init lock.
2. **Formal parity is committed, not ad-hoc.** `test_all_primitives_parity`
   (engine == `Backtester` == live venue), `test_determinism_two_process`,
   `test_golden_regression`/`test_golden_example_equity`,
   `test_broker_trader_parity`.
3. **Strict quality gates in `ci.yml`:** `ruff check`, `ruff format --check`,
   `ty check src/quant`, `uv run test` (78% coverage gate).
4. **Static security is live and clean.** CodeQL (security-and-quality on
   `quant/src`) on every push/PR + weekly: zero security alerts; the only
   non-security findings are the P1 families below.
5. **Dead code removed, silent handlers hardened.** Legacy module globals and
   bare `except: pass` blocks are gone, but the full-file scan shows orphaned
   seams and stale legacy docstrings remain (P0.10, P2.8).
6. **A clear, enforced architecture.** Import layering is enforced by a test,
   the 8-primitive set is counted, and backtest/live share one decision
   pipeline with the venue as the only seam.

Stable **because** of these. The work below is deliberate improvement on that
base — never the reverse.

---

## Full-file scan snapshot (`main` @ 01a8d5a)

**Scope:** every module under `quant/src/quant` (~87 files, ~8,900 lines) across
the decision path — engine, backtest driver, live `UnifiedTrader`, the 8
counted primitives, the data/cache/ws layer, config backends, and the strategy
SDK. Methods: manual read of shared orchestration plus four parallel sub-scans,
dead-code claims verified with repo-wide greps.

**Gates re-verified on the snapshot date (2024/25):**

| Gate | Result |
|---|---|
| `ruff check` / `ruff format --check quant/src` | clean |
| `ty check src/quant` (CI scope) | clean |
| `test_import_layering.py` | pass |
| `uv run ty check` (unscoped) | 63 diagnostics, **all in `quant/tests/`** (CI gate is `src/quant`-scoped and clean) |

**Verdict.** No parity-breaking hole in the shared orchestration, but the scan
found one latent cadence-classification bug (P0.1), boundary/validation and
seam gaps (P0.2–P0.9), orphaned legacy seams (P0.10), and the P1/P2 backlog.
The P0 backlog has now landed (see ``dx/p0-stabilization``); P1/P2 remain.

---

## The exemplar — `quant/src/quant/data/cache/core.py`

The bar every file is measured against:
- Named `NamedTuple` carriers for self-documenting data shapes.
- Every magic number hoisted to a module constant with a `why` comment.
- Section separators keep long files navigable.
- Self-contained comments/docstrings (AGENTS.md §7).
- Fail-fast robustness: explicit validation raises actionable messages.
- `from __future__ import annotations`, whole-file typing, no net-new
  non-leaf dependencies.

Four grading dimensions: **(1) self-containedness (§7), (2) magic-literal
hygiene, (3) duplication, (4) robustness.**

---

## P0 — Stabilization gaps (landed)

Each has a concrete fix and a pinning test. **Do these first**; P1/P2 follow.

| # | Finding | Fix |
|---|---|---|
| P0.1 | **`engine._is_daily_cadence` misclassifies cadences** — every minute cadence ends in `m`, read as *month*, so `1m…60m` → daily (un-gated) while `1wk`/`1mo` → intraday (wrongly gated). A minute strategy decides outside venue session hours (`engine.py:44-50`; confirmed live: `_is_daily_cadence("15m") is True`). | One canonical leaf predicate in `quant.utils.time` (a set: `1d/1wk/1mo`), imported by the engine; per-cadence unit test + parity test gating intraday ticks outside session hours. |
| P0.2 | **Order boundary-validation gaps.** `LIMIT` with `price=None` fills at market; a plain `str` side passes construction then breaks downstream; fractional-qty asymmetry (backtest simulates 0.5 shares, live drops `qty<1`). | Enforce in `Order.__post_init__`: coerce/reject non-`Side` sides, require price for `LIMIT`, reject non-finite qty; align the qty floor across seams. Extend `test_order.py` + a seam test. |
| P0.3 | **Backtest fill-ledger seams.** `submit(now=None)` applies fills but skips `_apply_fill` (trade_log/running_equity never update); partial-reduction PnL only books at full close; `_settle_trade` ignores `instrument.multiplier`; dead `None` guards make a malformed manage frame crash end-of-run. | Unify submission paths on `_apply_fill`; book partial-realized PnL at apply time; use `Instrument.pnl()`; replace `None` guards with `try/KeyError → skip + log`. Pin with a direct-seam close test. |
| P0.4 | **Portfolio `Position` gaps.** Flip branch leaves stale `cost_basis`/`avg_price` on a closed position; snapshot path drops `_extras` and stringifies `entry_time`; `from_position_dict` truncates `order_ids`. | Enforce CLOSED invariants in `apply`; persist `_extras` + real `entry_time` in `_snapshot`; carry full `order_ids`. Add a recovery round-trip test (snapshot and dict paths reconstruct an equal position). |
| P0.5 | **Live-session seams.** Forced-close buffer subtracted only on the calendar branch (config fallback has **zero** buffer); `MarketSchedule.is_market_open` compares `now.time()` to UTC bounds with no tz normalization (the naive-UTC contract is undeclared); `_client_for_order` routes unmapped strategies to the first client instead of failing. | Compute forced close in one place; normalize `now` via `to_utc_naive` + declare the contract in the docstring; fail loudly on unmapped strategies and warn on gating bypass. |
| P0.6 | **Config/loader boot seams.** First poll failure falls back to zero strategies with one log line; `strategy_loader` silently empties the book on a missing `"paper"` client; a `None`/read-only config setattr discards the whole instance. `LivePositionDict` declares an `OrderIds` dict the producer never emits. | Prominent boot ERROR on a failed first poll (hard-fail behavior is not assumed — loud + actionable by default); fail loudly on empty baskets; guard the override setattr; coerce/dead-drop `OrderIds`. |
| P0.7 | **Data-handler/aggregator seams.** `bars_dict[ticker][0]` indexed before the length check (works only because a broad `except` swallows it, pinned by a `NOTE: do not change`); unknown cadences silently fall back to wrong data (5m bars, `ohlcv-1m`, 15m buckets); ws worker drops poison items quietly; `databento_client` dereferenced unguarded; synthetic bounds not canonicalized. | Reorder the checks; reject unknown cadences loudly; surface a per-item error counter on the heartbeat; guard the deref; canonicalize bounds via `parse_naive_utc`. |
| P0.8 | **Sizing silent wrong-data fallback.** `_portfolio_equity` falls back to `cash` when `portfolio.equity` is not callable, sizing off the wrong base with no signal. | Assert `callable`; raise on incompatible portfolios; keep `cash` only as a documented fallback. |
| P0.9 | **`Events` docstring/behavior mismatch.** Docstring promises per-symbol closed-bar caching, but `process_strategy` builds events from due-only subscriptions, so non-due subscriptions read as `None`. | Declare intended semantics (due-only is defensible); add a multi-subscription test pinning what `events.bars()` returns. |
| P0.10 | **Dead-code sweep (verified: no src callers).** `EquityManager*` stack (never wired in), `live/utils.load_config`/`resolve_config_file`/`parse_interval`, `utils/positions.build_position_dict`, `venue/live._venue_id`, `market_schedule.force_close_time`, `base_backtest.all_signals`, `ws/aggregator._to_ns`, `backtest/utils.apply_breach_exit_cbbo`. Plus the MTM realized-fallback duplicate-index hole that breaks `.resample("D").last().ffill()`. | One cleanup PR per seam (wire-or-delete); re-home `parse_interval` if a caller appears; de-dupe MTM timestamps. `git grep` each name after landing to prove zero refs. |

**DoD for P0:** fixes + tests land together; `uv run test`, `ruff`, `ty check
src/quant`, import-layering, and the two-process golden stay green; each item
gets a line in its owning agent doc where behavior is pinned.

---

## P1 — Remove the four CodeQL suppressions (landed)

All four `query-filters` exclusions are removed; `query-filters` is empty and
the full `security-and-quality` suite runs unfiltered. What shipped, in
execution order:

| # | Rule | Design for the fix |
|---|---|---|
| P1.4 | `py/unnecessary-delete` | The `del`-parameter pattern exists at **5 sites**, not 1. Pick one convention for all (rename to `_`-prefixed params + ruff conformance, or `del` + one fixed comment). Verify zero after the sweep. |
| P1.3 | `py/unused-import` ×2 | `core/protocols.py` re-exports `PositionDict`/`DataHandlerProtocol` (`# noqa: F401`). Declare in `__all__` + the package facade so ruff and CodeQL see them as used. |
| P1.1 | `py/ineffectual-statement` ×25 | Every hit is a `...` body of an `@overload`/Protocol/stub. Give real status-meaningful bodies, or pull shared proto bodies into a mixin/helper. |
| P1.2 | `py/unsafe-cyclic-import` ×18 | Type-graph cleanup. Move `Side`/`OrderPriceType` to a leaf `quant/_types` (order/instruments/portfolio import them top-level); **make `make_order` a free `order.py` function instead of an `Instrument` method**, so the `instruments` package imports nothing from `order` at module level and the `order`↔`instruments` cycle disappears. **Do last; re-run the full suite + golden.** |

**DoD per task:** its `query-filters` line deleted, analysis green, `ruff`+`ty`+
import-layering green, rule does not reappear.

---

## P2 — Readability cleanup (mechanical, zero behavior change)

Open as of the scan:

| # | Item |
|---|---|
| P2.1 | **Design-letter sweep** — 8 refs across 7 files (`D4/D6/D13/D14` in `portfolio`, `instruments`, `data`, `trader`). Rewrite as plain prose; a design letter must never be the *reason*. |
| P2.2 | **Interval/daily convention dedup** — four daily-cadence spellings (`utils/time._DAILY_INTERVALS`, `engine._is_daily_cadence`, `data/_times._is_daily`, a literal `"1d"` trim) and five interval parsers (`utils/time._interval_timedelta`, `live/utils.parse_interval`, three `data_handler` mappers, `ws/aggregator._interval_minutes`) that disagree (e.g. a dead second `.replace("minute")` producing `"mute"`). P0.1 fixes the engine spelling; collapse the rest onto one leaf predicate + one table. |
| P2.3 | **Magic-literal hoisting** — `"1h"`+`100_000.0` (engine), `100_000.0` (portfolio), `1e-9`×2+`0.5` (instruments), `570`/`960` RTH minutes (data_handler, re-deriving `ws/aggregator`), session constants in `utils/time.py`, `0.04/252`+`*252` (backtest utils), `15_000` ms + `"0.1.0"` (monitor/emit), plus `ssm` (`timeout=2`/`"21600"`/`us-east-1`). |
| P2.4 | **Bare `(spec \`…\`)` doc anchors** (~26 files). Mostly supplements; a few defer the contract to the spec (`config/base.py:60`, `venue/live.py:40`, `data/ws/aggregator.py:163`). Prefer a self-contained sentence; a spec link never replaces the meaning. |
| P2.5 | **Default-hours + cadence constants duplicated** between `market_schedule.py` and `venue/base.py`/`backtest.py` (13:30/20:00/19:45/15-min force-close re-hardcoded). Import one leaf `session_defaults` so the trader gate and venue gate agree. |
| P2.6 | **Trade-log confidence lost** — `_settle_trade` hardcodes `"Confidence": 0.0`; the position's real value is available on the pre-close tuple. |
| P2.7 | **Legacy short-detection heuristic** — `compute_equity_curve` detects shorts via `Type==2/-1` magic values + `"PUT"`/`"SHORT"` substring tests; the trade log already carries `Direction`. |
| P2.8 | **Stale legacy-surface docstrings** — `live/trader.py` (removed `INTERVAL==MANAGE_INTERVAL` contract, dead `LIVE_DATA_DELAY_MINUTES` TODO, nonexistent `run_signals` pipeline), `backtest_data_handler.py` (`get_historical_data`, `config.INTERVAL`), `utils/positions.py` (`manage_trade`), `live/protocols.py`/`live/utils.py` (wrong `python/` path), `utils/fills.py`/`venue/live.py` (deleted executor paths). Rewrite against the current surface; links must resolve. |
| P2.9 | **Config poll only during market hours** — `_main_loop` gates before `config_sync.poll()`. Poll before the gate or document the window. |
| P2.10 | **`example_equity` rebuilds declarations** — constructs `EquityInstrument`/`Subscription` 2–3×. Build once or accept factories as the single point. |
| P2.11 | **Facade coherence** — `quant.core` exports only `TradingEngine` (not `Events`); `quant.live`/`quant.utils` are 0-byte facades; `DataSourceProtocol` (a data concern) only importable from `quant.venue`. Align `__all__`s with the 8-primitive index in `docs/primitives.md`. |
| P2.12 | **Small nits** — stringly-typed `side="ask"/"bid"/"nearest"` (misspellings fall into `"nearest"`); mixed `.value`-string vs identity `Side` checks; untyped `pre` tuple destructure; ~4× copy-pasted `.tz_convert(None)` idiom; `setup_logging` ~150-line monolith; `instruments/_registry` duplicates `OptionInstrument.__post_init__`; sizing floor-division shapes + risk sentinel re-derived; wall-clock `created_at` in a determinism type. |
| P2.13 | **Copy-pasted canonical column rename + RTH literals** — `.rename({open→Open, …})` copy-pasted 6× in `data_handler.py` (the concept already exists as `BARS_COLUMNS`/`normalize_bars_frame`); RTH `570`/`960` inline; rate-limiter `60`/`0.1` and `chunk_days=30` deserve names. |

---

## P3 — Deferred / ideas

- **Real broker paper runbook** — documented paper dry run (`quant[alpaca]`,
  `QI_CONFIG_BACKEND=file`, `UnifiedTrader().run()`). CI can't cover it; also
  exercises P0.6's boot diagnostics.
- **Age ∥ duration spans** — no age span is registered yet; the docstring
  over-promises until then; `monitor/emit.py` should retry a transient OTel
  import failure instead of setting `missing=True` forever.
- **Live broker parity fixture reuse** — surface the broker-backed parity
  helper as a conftest fixture.
- **Full-repo `ty check` noise** — 63 diagnostics, all in `quant/tests/`;
  fix `_replay_runner`'s `sys.path` import and the `LiveExecutionClient(...)`
  test double before enabling test-scoped type checking.
- **In-tree runtime cache artifact** — a populated cache sits at
  `quant/src/quant/data/data_cache/` (gitignored, 0 tracked files) but
  `resolve_cache_root` now points at `~/.qi/cache`; delete the in-tree copy.
- **`ConfigSync` shell check** — confirm it earns its file after P0.6 lands.
- **Multiplier-aware futures PnL** — route `_settle_trade` through
  `Instrument.pnl()` once futures accounting lands (P0.3).

---

## CodeQL posture

CodeQL can't assess §7 self-containedness, magic literals, or duplication —
those stay human/lint gates. Current split:
- **Fixed in code:** `py/unused-global-variable` ×3, `py/empty-except` ×4.
- **All four exclusions removed (P1 landed):** `query-filters` is empty. Stubs
  get real effectful bodies (py/ineffectual-statement); Side/OrderPriceType moved
  to leaf `quant/_types`; **`make_order` ceased to be an `Instrument` method and
  became a free `make_order(instrument, …)` in `quant.order`**, so the
  `instruments` package no longer imports `order` at module level and the
  `order`↔`instruments` cycle is gone (py/unsafe-cyclic-import); core/protocols
  re-exports in `__all__` + facade (py/unused-import); stray
  `del <unused-param>` lines removed (py/unnecessary-delete).
- **Zero security alerts.** Keep `security-and-quality` on `quant/src`.
- CodeQL does not see the P0 findings (cadence heuristic, seam divergences,
  orphans, doc drift) — P0 is a human-gate layer on top.

---

## Definition of done before reopening major work

- [x] P0.1 cadence fix (`1d`/`1wk`/`1mo` on one canonical predicate; minute bars gated) + per-cadence test.
- [x] P0.2 order boundary validation; P0.3 ledger unification + multiplier/fill-guard fixes (golden shifted by booking partial PnL — intentional).
- [x] P0.4 portfolio invariants + snapshot/dict round-trip test.
- [x] P0.5 session-seam fixes (buffer, naive-UTC, unmapped-strategy fail-loud).
- [x] P0.6 config boot diagnostics; P0.7 data-handler/aggregator seams; P0.8 sizing branch.
- [x] P0.9 `Events` alignment; P0.10 dead-code sweep (`git grep` each removed name).
- [x] P1.4/P1.3/P1.1/P1.2 landed — all four `query-filters` removed (empty), analysis green.
- [ ] P2.1 design-letter sweep; P2.2 interval/daily dedup; P2.8 stale-doc sweep.
- [ ] `uv run test` green, `ruff check .` + `format --check` clean, `ty check src/quant` clean.
- [ ] CodeQL green on `quant/src` with `query-filters` empty.
- [ ] `docs/`, the CodeQL config, and owning agent docs stay in sync.