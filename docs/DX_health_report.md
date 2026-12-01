# Qi — DX Health Report & Roadmap

> Living document. State snapshot and prioritized DX roadmap for the current
> `main`. It is maintained as the codebase drifts — update it whenever a task
> lands or a gate changes. The standard every file is measured against is the
> `quant/src/quant/data/cache/core.py` exemplar (§ exemplar below).

---

## Why we're stable (the baseline we're protecting)

`main` is **green and deterministic** across every change. This is not a
coincidence — it's held by a small set of concrete gates:

1. **Deterministic CI that no longer flakes.** The SQLite constructor race
   (`sqlite3.OperationalError: database is locked` in `data/cache/core.py`)
   was the one flaky test; it's fixed with a serialized catalog-init lock and
   now passes under stress. CI — Test Suite is green on every commit.
2. **Formal parity/validation is a committed test, not a one-off.**
   - `test_all_primitives_parity` — engine decision path == `Backtester`, and
     **live venue == backtest decisions** (offline stub broker), + golden.
   - `test_determinism_two_process` — two-process golden replay.
   - `test_golden_regression` / `test_golden_example_equity` — frozen artifact.
   - `test_broker_trader_parity` — the broker-backed `UnifiedTrader` (mocked
     Alpaca) executes and is byte-identical across reruns.
3. **Strict quality gates in CI (`ci.yml`):** `ruff check`, `ruff
   format --check`, `ty check src/quant`, `uv run test` (78% coverage gate).
   Current: **601 passed / 81.7% coverage**, all gates clean.
4. **Static security analysis is live and clean.** CodeQL (security-and-quality
   on `quant/src`) on every push/PR + weekly: **zero security alerts**, and the
   non-security findings have been resolved or explicitly scoped (§ CodeQL).
5. **Dead code removed, silent handlers hardened.** Dead module globals
   (`trader._LIVE_DATA_DELAY_MINUTES`, `engine.logger`, `data_handler._log`)
   and bare `except: pass` blocks are gone — the robustness contract is now
   explicit, not incidental.
6. **A clear, enforced architecture.** Import layering is enforced by a test
   (not a linter), the 8-primitive set is counted, and backtest/live share the
   same decision pipeline with the venue as the only seam.

We're stable **because** of those reasons. The work below is **deliberate
improvement on top of a stable base** — never the reverse.

---

## The exemplar — `quant/src/quant/data/cache/core.py`

The bar every file is measured against. Copyable habits:

- **Named `NamedTuple` carriers** (`_DayGroup`, `_OrphanedFile`,
  `_CommitContext`) make data shapes self-documenting.
- **Every magic number hoisted to a module constant with a `why` comment**
  (`_NS_PER_DAY`, `_RACE_RESYNC_ATTEMPTS`, `_INACTIVE_RECLAIM_AGE`,
  `_DEFAULT_BUSY_TIMEOUT_MS`, `_CHECKSUM_CHUNK_BYTES`).
- **Section separators** keep long files navigable.
- **Self-contained comments/docstrings** (AGENTS.md §7) — understandable from
  the words on the line alone.
- **Fail-fast robustness**: explicit validation raises actionable messages
  rather than silently swallowing.
- `from __future__ import annotations`, whole-file typing, no net-new
  non-leaf dependencies.

Four dimensions grade everything: **(1) self-containedness (§7), (2)
magic-literal hygiene, (3) duplication, (4) robustness.**

---

## Prioritized DX roadmap

> Priorities are value-divided-by-risk. P1 removes CodeQL suppressions by
> restructuring (value: no hidden findings), lowest-risk first. P2 is
> readability cleanup — mechanical, zero behavior change. P3 is deferred ideas.

### P1 — Remove the four CodeQL suppressions by changing the code

Today `.github/codeql.yml` carries `query-filters` exclusions for four
*quality* families. **Do not leave these in place.** Restructure the code so
each query passes with **no** exclusion, then delete its `query-filters` line.
All are triaged at the code level; these are the intended designs, in
execution order:

| # | Rule | Design for the fix | Risk |
|---|---|---|---|
| P1.4 | `py/unnecessary-delete` ×1 | `NoopEmitter.emit` uses `del event` to acknowledge the unused param. Replace with a typed no-op that references it (`assert event is not None`, or a debug log of its keys); keep ruff ARG + `ty` conformance. | low |
| P1.3 | `py/unused-import` ×2 | `core/protocols.py` re-exports `PositionDict` & `DataHandlerProtocol` for consumers (`# noqa: F401`). Declare them in `__all__` + the package facade so ruff *and* CodeQL see them as used; drop the noqa + exclusion. | low |
| P1.1 | `py/ineffectual-statement` ×25 | Every hit is a `...` body of an `@overload`/`Protocol`/abstract stub. Give each a real, status-meaningful body where the language allows (`@overload` may `raise NotImplementedError`), or pull shared proto bodies into a concrete mixin/helper. Keep `ty` green. | medium |
| P1.2 | `py/unsafe-cyclic-import` ×18 | Every hit is an `if TYPE_CHECKING:` type-only import in `order.py` / `instruments/*` / `portfolio/base.py` (`Side`, `OrderPriceType`, `Instrument`). Break the module cycle: move the shared enums/types to a leaf `_types` module so the DAG is acyclic, drop the `TYPE_CHECKING` wrappers. The import-layering test must still pass. **Do last, and re-run the full suite + two-process golden.** | high |

**DoD per task:** its `query-filters` line is deleted, analysis reruns green,
`ruff` + `ty` + import-layering stay green, and the rule does not reappear.

### P2 — Readability cleanup (mechanical, zero behavior change)

| # | Item | Detail |
|---|---|---|
| P2.1 | **Section-1 design-letter sweep** | Drop the ~10 *design-letter* refs — `D4` (`portfolio/*`), `D6` (`trader.py`), `D13` (`data/*`), `D14` (`instruments/*`) — leaving the self-contained sentence that stays on the line. These are the only definite §7 violations. |
| P2.2 | **Interval/daily convention dedup** | The "is this daily?" predicate and the interval tables are still multi-spelled: `utils/time._DAILY_INTERVALS` vs `engine._is_daily_cadence` vs `data/_times._is_daily` vs `backtest_data_handler "1d"`; and `data_handler` carries `_map_interval_to_timeframe` / `_normalize_interval` / `_interval_to_schema`. Collapse onto one canonical daily predicate (`utils/time`) + one table in `data_handler`. |
| P2.3 | **Magic-literal hoisting** | Hoist (with `why` comments) `"1h"` + `100_000.0` fallbacks (`engine`), `100_000.0` (`portfolio`), `1e-9` (`instruments`), `570` RTH minutes (`data_handler`), `timeout=2`/`"21600"` (`ssm`). |
| P2.4 | **Bare `(spec \`…\`)` doc anchors** (~25) | Not violations, but the exemplar has none. Prefer a self-contained sentence; a spec link may supplement, never replace, the meaning. |

### P3 — Deferred / ideas

- **Real broker paper runbook** — a documented paper-account dry run
  (`quant[alpaca]`, `QI_CONFIG_BACKEND=file`, `UnifiedTrader().run()`). CI can't
  cover this (needs live creds + market hours); it's the one gap between
  formal parity validation and a live broker.
- **Age ∥ duration spans** — the observability design keeps staleness
  perpendicular to duration, but no age span is registered yet. A producer
  that measures feed staleness adds its member to `SpanName` and it flows
  through the OTel consumer automatically.
- **Live broker parity fixture reuse** — surface the broker-backed
  `UnifiedTrader` parity helper as a conftest fixture so more live tests reuse
  it without rebuilding mocks.

---

## CodeQL posture

CodeQL cannot assess §7 self-containedness, magic literals, or duplication —
those stay human/lint gates. It covers correctness/security and dead code.
Current split:

- **Real findings — fixed in code:** `py/unused-global-variable` ×3 (dead
  globals removed), `py/empty-except` ×4 (silent handlers now commented).
- **Interim suppressions:** the four families in P1. `py/ineffectual-statement`,
  `py/unsafe-cyclic-import`, `py/unused-import`, `py/unnecessary-delete` are the
  current `query-filters` entries; removing them is P1's whole point.
- **Zero security alerts.** Keep the `security-and-quality` suite on
  `quant/src`.

---

## Definition of done before reopening major work

- [ ] P1.4, P1.3, P1.1, P1.2 landed — `query-filters` empty, analysis green.
- [ ] P2.1 design-letter sweep; P2.2 interval/daily dedup; P2.3 magic literals.
- [ ] `uv run test` green, `ruff check .` + `format --check` clean, `ty check` clean.
- [ ] CodeQL green on `quant/src` with `query-filters` empty.
- [ ] `docs/` stays in sync (this roadmap list and the CodeQL config).