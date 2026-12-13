# Qi Roadmap — long-term goals

Tracks the strategic arc Qi is on. Short-term, actionable work lives in the
active OpenSpec change(s) under `openspec/changes/`; this file is the *why
next*, the intended direction across releases. It is not a promise or a
schedule — it records direction so agents and contributors can tell "in
scope for later" from "out of scope, deliberately."

## Current focus: the strategy-owned run

Qi has re-oriented its strategy-authoring surface from "a passive protocol an
engine drives through a fixed node pipeline" toward "**an author-owned class
(`StrategyBase`) that fetches its own data, ingests portfolio/account state,
and produces typed Orders to a venue**." The engine was **deleted, not
demoted** — there is no shared decision harness left; `StrategyBase.run` is the
determinism / replay / parity carrier both environments drive. Cadence is
**strategy-owned, not bar-driven**: `fetch` decides when and what it publishes,
and the venue session calendar still gates each dispatched run. This is the
foundation everything below builds on.

## Long-term goals

### 1. Generalize data ingestion breadth — bars first, then the rest

Support every data *type* Nautilus Trader does, on a schedule that keeps Qi
boring and truthful while it broadens:

- **[in progress] Bars first.** The dataflow surface ships bars-only
  (`bars@interval`), matching today's OHLCV reality, so the new strategy shape
  and venue-order seam land without a data-breadth dependency.
- **Ticks / trades** next — quote/trade streams for the same instruments.
- **Order-book (L1 → L2)** — top-of-book and depth/delta subscriptions for
  quote-driven and market-making strategies.
- **Multi-asset / derived markets** — an underlier plus its option chain, a
  future's front/back monthly contracts, options-on-futures; one strategy
  acting across several instruments.

Each step is a *data-port* widening, not a strategy-surface change: strategies
declare feeds, the cross-strategy data port decides how to fulfill them in
backtest (replay) and live (stream).

### 2. Re-derive and re-document the correctness story

The parity/truthfulness thesis holds — same strategy body both environments,
venue as the only seam — but it must be **re-stated** for the reframed
architecture (author-owns-decision, event-replay determinism) rather than the
old "engine owns every decision" framing. A later task updates the user-facing
correctness material (whitepaper, evaluation methodology, extensibility) to
match. **Specs and internals stay the source of truth through the refactor**;
docs catch up once the seams are stable.

### 3. Keep the SDK lean and the primitive count honest

As data breadth and the strategy surface widen, Qi must hold the "boring,
forkable foundation" line against Nautilus-style framework bloat: breadth on
the *data* and *seam* side, not on the *strategy* side. The closed-primitive set
stays counted; new composed conveniences are concepts, never 9+th primitives.

### 4. Deployment: publish example infra recipes, not a provisioning tower

Qi used to ship an opinionated provisioning + deploy stack (OpenTofu staging/prod
EC2, SSM-secret bootstrap, a seen-but-unreferenced GitHub Actions deploy
workflow, and a systemd/shell-script tower). It was fragile, host-specific, and
a poor default for other operators, so it was removed. Instead Qi documents the
deployment **contract** — config backends (`file`/`env`/`ssm`), broker-as-
source-of-truth live state (no `trader_state.json`), a graceful-SIGTERM
lifecycle, and the OTel emit seam — and serves a small set of **example
recipes** (a container image plus an optional systemd unit, a
Coolify/Railway/Fly manifest, a Nomad job with Vault) that an operator forks
into their own setup. No single recipe is "the official deployment"; each is a
documented starting point.

## Actionable follow-ups (carried from the lean-engine audit, PR #11)

Concrete, scoped work deferred out of the P0/P1 lean-engine hygiene PR. Each is
self-contained and keeps the invariants (one pipeline, adjusted bars,
strategy-owned cadence, determinism, import layering) intact. Tracked here so
nothing dangles; open a small issue or change per item when picked up.

1. **Split the data primitive.** `AlpacaDataHandler` (≈1200 LOC) is a monolith:
   broker TradingClients, REST + Databento fetch, the MemBars fast path, the
   Arrow cache facade, ws-stream lifecycle, and options reference data. Extract
   into `providers/` (Alpaca REST, Databento), a `mem/` fast path, and a thin
   handler, keeping the feed-keyed `get_data(feed, ...)` seam and canonical
   `BARS_COLUMNS` shape identical. Golden/determinism + live tests gate it.
2. **Extract `get_historical_data`'s nested paths.** The MemBars / gap-repair /
   full-fetch branches deserve dedicated `_serve_from_mem` / `_repair_gaps` /
   `_assemble_parts` private methods.
3. **Drop the equity-curve direction heuristic.**
   `base_backtest.compute_equity_curve` infers short/long by string-matching
   the legacy `Signal` for "PUT"/"SHORT" plus magic `t_type` values. Derive
   direction from the typed `Direction` field instead — a behavior change that
   needs a domain-confirmed rule and a golden re-check.
4. **Single instrument-class resolver.** `instruments/_registry`,
   `order._INSTRUMENT_CLASSES`, and `portfolio._INSTRUMENT_FOR_ASSET` enumerate
   the closed instrument set three ways; unify behind one resolver so a new
   asset class touches one seam (guarded by position/order round-trip goldens).
5. **Canonical cadence table + raise on unknown interval.**
   `utils/time._interval_timedelta` silently falls back to 60-min on an
   unparseable cadence; unify the intraday interval tables and raise instead of
   assuming a default.
6. **Sector-rebalance recipe: read-only turnover / trade-history / tax-lot
   context on `Portfolio`.** The strategy-owned fetch/data-entry surface and
   multi-position views already exist; `decide` still lacks turnover, trade
   history, and tax-lot context. Requires a real fill ledger (closed positions
   zero their exit/price facts today). A *concept*, not a new primitive.

Small hygiene nits also left for a P2 pass: single `BUFFER_MAXLEN` constant,
`PipelineNodes.by_name` as a module constant, and module docstrings for
`base_backtest.py` / `backtest/utils.py` / `market_schedule.py`.

## Cross-cutting constraints

- **Parity by construction** is non-negotiable: any widening must preserve
  "same strategy code both environments; only the venue fills differ," guarded
  by deterministic event-replay golden tests.
- **Adjusted-bar / no-lookahead discipline** continues to apply to whatever
  data type is added.
- **Boring first:** a new capability ships in its simplest form, then broadens
  (bars before ticks before books) — never the reverse.