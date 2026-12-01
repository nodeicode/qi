# Qi — DX / code-health audit (living document)

> Refresh of the local DX health audit against **current `main`** after the
> stabilisation pass (OTel monitor consumer, config consolidation, quantstats
> metrics, dead-code removal). This is a maintained record that drifts with
> the codebase — update it whenever the referenced surface changes. It is the
> input that tunes the CodeQL CI gate (see the final section).

## The exemplar — `quant/src/quant/data/cache/core.py`

This module is the bar every other file is measured against for DX and
readability. Its concrete, copyable habits:

- **Named type aliases and `NamedTuple` carriers** (`_DayGroup`, `_OrphanedFile`,
  `_CommitContext`) make data shapes self-documenting instead of ad-hoc tuples.
- **Every magic number hoisted to a module constant with a `why` comment**:
  `_NS_PER_DAY`, `_RACE_RESYNC_ATTEMPTS`, `_INACTIVE_RECLAIM_AGE`,
  `_DEFAULT_BUSY_TIMEOUT_MS`, `_CHECKSUM_CHUNK_BYTES`.
- **Section-separator comments** (`# ---- Title ----`) group DDL, pipelines,
  and helpers so a long file stays navigable.
- **Every method has a self-contained docstring**; inline `#` notes are
  understandable from the words on the line alone (AGENTS.md §7).
- **Fail-fast robustness**: explicit validation and defensive checks raise
  with actionable messages rather than silently swallowing.
- `from __future__ import annotations`, whole-file typing, and no net-new
  non-leafs dependencies.

## Status after the stabilisation pass

The previous draft's systemic findings were largely actioned. **Resolved:**

| Finding (was) | Resolution |
|---|---|
| `data_handler.py` `.env` path → nonexistent `quant/src/quant/.env` (credentials never loaded) | Resolves to the repo root; missing file is silent (env-set creds still work) |
| `engine._BUFFER_MAXLEN=64` documented but never enforced | `_prune_buffers()` now evicts the oldest buffer; the bound is real |
| Dead write-only `ssm._cached_value` | Removed |
| Dead `venue/live._coerce_now` | Removed |
| `core/_utils.py` changelog docstring enumerating deleted names (§7) | Rewritten self-contained |
| `config/__init__.py` bare `design D6` anchor | Removed |
| Legacy-name comment refs (`ExecutorRouter`/`MarketSchedule`/etc.) in `venue/*` | Rewritten self-contained |
| Unrealized "age span" claim in `observability.py` | Demoted to an honest "no age spans registered yet" note |
| Bespoke backtest metrics + DSR/PSR/Monte-Carlo (`calculate_metrics`) | Replaced with `quantstats`-backed standard metrics |
| Orphaned `live/config_sync.py` compat shim | Deleted; consolidated on `quant.config.sync` |
| Monitor consumer emitting into a void (sidecar not in repo) | Built-in OpenTelemetry consumer (`quant.live.monitor.emit`) |

**Gate health:** `uv run test` → **601 passed, 81.7% coverage** (gate 78%);
`ruff check .` + `ruff format --check` clean; `ty check src/quant` clean.
Live/broker parity is now an explicit test (`test_broker_trader_parity.py`).

## Scoring (across the four dimensions)

Dimensions: **(1) self-containedness (§7), (2) magic-literal hygiene,
(3) duplication, (4) robustness.**

| Area | Grade | Highest-value remaining item |
|---|---|---|
| engine (`core/engine.py`) | **Good** | `_is_daily_cadence` duplicates the daily-interval convention (dim 3); `"1h"`/`100_000.0` fallbacks uncommented (dim 2) |
| core `_utils` / `protocols` | **Good** | bare `(spec \`strategy-authoring\`)` doc anchor (dim 1) |
| observability | **Good** | none blocking |
| config (`config/*`) | **Good** | `(spec \`runtime-config\`)` doc anchors repeat in every module (dim 1); `ssm` `timeout=2` magic (dim 2) |
| venue (`venue/*`) | **Good** | a handful of `(spec \`…\`)` anchors (dim 1) |
| portfolio (`portfolio/*`) | **Good** | **`design D4` design-letter refs** (dim 1, strongest violation in-tree) |
| instruments (`instruments/*`) | **Good** | **`design D14` design-letter refs ×4** (dim 1); `1e-9` epsilon uncommented (dim 2) |
| data (`data/*`) | **Good** | **`design D13` refs ×2**; interval/daily convention still multi-spelled (dim 3) |
| live / trader / monitor | **Good** | `design D6` at `trader.py:116` (dim 1) |
| backtest | **Good** | — |

## Remaining findings, prioritised

### 1. Design-letter references — the only definite §7 violations left (~10 sites)

These cite internal plan letters as the explanation and are exactly what the
exemplar avoids (nothing in `core.py` references a plan):

- `portfolio/__init__.py`, `portfolio/base.py` → **`design D4`** / `(spec \`portfolio\`, D4)`
- `instruments/__init__.py`, `instruments/_registry.py`, `instruments/base.py` (×2) → **`design D14`**
- `data/__init__.py`, `data/_registry.py` → **`design D13`**
- `live/trader.py:116` → **`design D6`**

Fix: drop the letter; keep the sentence already on the line. Mechanical, no
behavior change.

### 2. Bare `(spec \`capability\`)` doc anchors (~25 sites)

Not a violation of the letter (they name a capability, not a ticket), but the
exemplar has none. Treat as soft debt: prefer a self-contained sentence; a spec
link may *supplement* but never *replace* the meaning.

### 3. Magic literals with no rationale

- `engine.py` — `cadence … else "1h"` (×2), `INITIAL_CAPITAL` default `100_000.0`.
- `portfolio.py` — `starting_equity=100_000.0` default + snapshot fallback.
- `instruments/base.py` — `1e-9` rounding epsilon (uncommented).
- `data_handler.py:267` — `570` = 9:30 ET in minutes (RTH boundary), no comment.
- `config/ssm.py` — `timeout=2`, `"us-east-1"` fallback, `"21600"` TTL.

Fix: hoist each to a module constant with a `why` comment, per the exemplar.

### 4. Duplication — the "daily"/interval convention is still multi-spelled

- Daily: `utils/time._DAILY_INTERVALS` vs `core/engine._is_daily_cadence` vs
  `data/_times._is_daily` (private) vs `backtest_data_handler` `interval == "1d"`
  vs `data_handler` `["1d","d"]` checks — at least four spellings of "is this
  daily?".
- Interval tables: `data_handler` carries `_map_interval_to_timeframe`,
  `_normalize_interval`, and `_interval_to_schema` as three parallel tables (plus
  the uncommented `"5m"→ohlcv-1m` in `_normalize_interval`).

Fix: keep one canonical daily predicate (in `utils/time`) and one interval table
in `data_handler`; derive the others from it.

### 5. Deliberate, documented TODOs (not debt — keep)

- `trader.py:110` — `LIVE_DATA_DELAY_MINUTES=0` pending a real-time SIP upgrade.
- `data/ws/streams/alpaca.py:60` — `url_override` feed workaround, **still
  required** at the pinned `alpaca-py==0.43.2` (its `StockDataStream` rejects
  `DataFeed.DELAYED_SIP`); verified against the installed pin.

### 6. Not-a-finding: abstract NotImplemented

`config/base.py`, `strategies/base.py`, `backtest/base_backtest.py` raise
`NotImplementedError` as abstract-contract stubs — intentional, not incomplete.

## Tuning static analysis (CodeQL) from this report

CodeQL (GitHub's static security/correctness analyzer) cannot assess §7
self-containedness, magic literals, or duplication — those stay human/lint gates
(`ruff` + review, benchmarked against `core.py`). CodeQL covers the **other
half**: correctness/security and dead code. The workflow in
`.github/workflows/codeql.yml` is scoped to `quant/src`, runs on every push/PR
to `main` and weekly, and uses the `security-and-quality` suite.

**First-run triage (every non-security finding was inspected at the code):**

* **Real issues — fixed in code:**
  - `py/unused-global-variable` ×3 — genuinely dead module globals
    (`trader._LIVE_DATA_DELAY_MINUTES`, `engine.logger`, `data_handler._log`)
    removed.
  - `py/empty-except` ×4 — silent handlers hardened with self-contained `why`
    comments (heartbeat must not halt the loop; parse fallbacks).
* **Interim suppressions — DO NOT leave these in place; restructure the code
  so each query passes natively, then delete the `.github/codeql.yml`
  `query-filters` entry.** See the task list below for the intended design of
  each fix:
  - `py/ineffectual-statement` (25)
  - `py/unsafe-cyclic-import` (18)
  - `py/unused-import` (2)
  - `py/unnecessary-delete` (1)

## Tasks — remove the CodeQL suppressions by changing the code

Each task keeps `query-filters` narrow today but sets the target as: the query
passes with **no** exclusion, because the code no longer triggers it.

1. **`py/ineffectual-statement` — structure stub bodies so `...` is not dead.**
   Every hit is a `...` body of an `@overload`, `Protocol`, or abstract method.
   Goal: make each pass without a suppression — e.g. replace `...` with an
   explicit, status-meaningful body where the language allows (`@overload`
   bodies may raise `NotImplementedError`, the documented overload contract),
   or pull shared Protocol stub bodies into a concrete helper/mixin so
   `Protocol` methods close over a real (non-`)`-only) default. Preserve type
   checking; verify with `ty` after each change.
2. **`py/unsafe-cyclic-import` — break the instrument ↔ order ↔ portfolio
   module cycle.** Every hit is an `if TYPE_CHECKING:` type-only import in
   `order.py`, `instruments/*`, and `portfolio/base.py` (`ty`/mypy-only names:
   `Order`, `OrderPriceType`, `Side`, `Instrument`). Goal: an acyclic module
   DAG with **no** module-level import that CodeQL can see (including behind
   `TYPE_CHECKING`) — move the shared enums/types (`Side`, `OrderPriceType`,
   `Instrument`) into a leaf `quant.core._types`/`quant.utils` module that
   order/instruments/portfolio all import one-way, and drop the `TYPE_CHECKING`
   wrappers. The import-layering test must still pass.
3. **`py/unused-import` — make the two re-exports visible to the analyzer.**
   `core/protocols.py` re-exports `PositionDict` and `DataHandlerProtocol` for
   consumers (marked `# noqa: F401`). Goal: declare the re-export so both ruff
   and CodeQL see the names as used — add them to the module `__all__` (and the
   package facade), so the `# noqa` and the exclusion can be dropped.
4. **`py/unnecessary-delete` — acknowledge the unused param without `del`.**
   `NoopEmitter.emit` uses `del event` to mark the parameter unused. Goal:
   match the `Emitter` protocol parameter while keeping the body meaningful to
   static analysis — e.g. reference `event` in a no-op with real type meaning
   (an `assert event is not None` guard, or a debug log of its keys) — and
   drop the exclusion. Confirm ruff ARG + `ty` conformance still pass.

**Definition of done for each:** its `query-filters` line is removed from
`.github/codeql.yml`, the analysis reruns green, `ruff` + `ty` + the import
layering test stay green, and the removed rule does not reappear as an alert.

## Definition of done before reopening major work

- [ ] Section-1 design-letter sweep (`D4`/`D6`/`D13`/`D14` → self-contained sentences).
- [ ] Interval/daily convention deduped onto `utils/time` + one `data_handler` table.
- [ ] Magic-literal hoisting in `engine`, `portfolio`, `instruments`, `data_handler`, `ssm`.
- [ ] **Remove the four CodeQL `query-filters` exclusions by restructuring code**
      (ineffectual-statement stub bodies, instrument↔order↔portfolio cycle,
      re-export visibility, unused-param idiom) per the task list above.
- [ ] `uv run test` green, `ruff check .` + `format --check` clean, `ty check` clean.
- [ ] CodeQL analysis green and warning-free on `quant/src` with `query-filters` empty.