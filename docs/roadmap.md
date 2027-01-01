# Qi Roadmap — long-term goals

Tracks the strategic arc Qi is on. The current contract lives in the capability
specs under `openspec/specs/`; this file is the *why next*, the intended
direction across releases. It is not a promise or a schedule — it records
direction so agents and contributors can tell "in scope for later" from "out of
scope, deliberately."

## Where the surface is now

The strategy-authoring surface is author-owned: `fetch` reads the series the
strategy holds and decides delivery, `decide` is a single body that both
evaluates open positions and generates entries, and the result is typed `Order`s
routed to the strategy's declared venue. `StrategyBase.run` is the determinism /
replay / parity harness. Backtest and live differ only in the venue's execution
client and the data handlers a host injects at construction; a live process is a
host's own code, not SDK surface.

The next frontier is breadth on the *data* and *seam* side — more series a
handler can answer, more venues, more execution flavors — without widening the
strategy body.

## Long-term goals

### 1. Generalize data ingestion breadth — bars first, then the rest

Support the data *types* a serious venue needs, on a schedule that keeps Qi
boring and truthful while it broadens:

- **[shipped] Bars first.** The SDK ships bars only — a handler answers the
  `bars` series (adjusted) and optionally `raw_bars` (unadjusted) at a cadence —
  matching today's OHLCV reality, so the strategy shape and the venue order seam
  land without a data-breadth dependency.
- **Ticks / trades** next — quote/trade streams for the same instruments.
- **Order-book (L1 → L2)** — top-of-book and depth/delta series for
  quote-driven and market-making strategies.
- **Multi-asset / derived markets** — an underlier plus its option chain, a
  future's front/back monthly contracts, options-on-futures; one strategy
  acting across several instruments.

Each step widens what a handler serves, not the strategy surface: a read
already names its series at the call site
(`get_data(instrument, kind, cadence, start, end)`), so a new `kind` is a new
series on a handler — and the strategy that wants it holds that handler — not a
new declaration the engine has to fulfil.

### 2. Keep the correctness story current as the seams widen

The parity/truthfulness thesis holds — same strategy body in both environments,
with the venue's execution client and the injected handlers as the only seams —
and it is only useful while the docs and specs say what the code does. Every
capability change updates the spec it changes, the matching `agents/*.md` page,
and any runnable snippet in `docs/`. Docs are not a separate later phase.

### 3. Keep the SDK lean and the primitive count honest

As data breadth and the strategy surface widen, Qi must hold the "boring,
forkable foundation" line against framework bloat: breadth on the *data* and
*seam* side, not on the *strategy* side. The closed-primitive set stays counted
at 7; new composed conveniences are concepts, never 9th primitives.

### 4. Deployment: publish example infra recipes, not a provisioning tower

Qi used to ship an opinionated provisioning + deploy stack (staging/prod cloud
instances, a secret-bootstrap path, an unreferenced deploy workflow, a
systemd/shell-script tower). It was fragile, host-specific, and a poor default
for other operators, so it was removed. Instead Qi documents the deployment
**contract** — a host that owns credentials, configuration and supervision (the
broker account is the live state), a graceful-SIGTERM lifecycle, and the
OpenTelemetry emit seam — and serves a small set of **example recipes**
(`examples/live_host.py` plus the operator-facing guidance in
`docs/deployment.md`) that an operator forks into their own setup. No single
recipe is "the official deployment"; each is a documented starting point.

## Actionable follow-ups

Concrete, scoped work deferred out of earlier lean-engine passes. Each is
self-contained and keeps the invariants (one pipeline, adjusted bars,
strategy-owned schedule, determinism, import layering) intact. Tracked here so
nothing dangles; open a small issue or change per item when picked up.

1. **Split the data primitive.** `AlpacaDataHandler` (≈1200 LOC) is a monolith:
   REST + Databento fetch, the MemBars fast path, the Arrow cache facade,
   ws-stream lifecycle, and options reference data. Extract into `providers/`
   (Alpaca REST, Databento), a `mem/` fast path, and a thin handler, keeping the
   `get_data(instrument, kind, cadence, start, end)` read and the canonical
   `BARS_COLUMNS` shape identical. Golden/determinism + live tests gate it.
2. **Extract `get_historical_data`'s nested paths.** The MemBars / gap-repair /
   full-fetch branches deserve dedicated `_serve_from_mem` / `_repair_gaps` /
   `_assemble_parts` private methods.
3. **Drop the equity-curve direction heuristic.**
   `base_backtest.compute_equity_curve` infers short/long by string-matching
   the trade log's `Signal Name` for "PUT"/"SHORT" plus magic `Type` values.
   Derive direction from the typed order/fill data instead — a behavior change
   that needs a domain-confirmed rule and a golden re-check.
4. **Single instrument-class resolver.** `instruments/_registry`,
   `order._INSTRUMENT_CLASSES`, and `portfolio._INSTRUMENT_FOR_ASSET` enumerate
   the closed instrument set three ways; unify behind one resolver so a new
   asset class touches one seam (guarded by position/order round-trip goldens).
5. **Canonical cadence table + raise on unknown interval.**
   `utils/time._interval_timedelta` silently falls back to 60-min on an
   unparseable cadence; unify the intraday interval tables and raise instead of
   assuming a default.
6. **Strategy-registry consumer.** The registry (`get_strategy`, the
   `quant.strategies` entry-point group, and the optional `build=` instruction)
   no longer has a runtime consumer: the host module that followed it was
   removed with the live runtime, the backtester composes through its own
   `strategy_build`, and a host constructs its strategies directly. Either give
   the registry a consumer again (a host that resolves a configured basket by
   name) or retire it, so it stops reading as a required integration point.
7. **Sector-rebalance recipe: read-only turnover / trade-history / tax-lot
   context on `Portfolio`.** Multi-position views already exist; `decide` still
   lacks turnover, trade history, and tax-lot context. Requires a real fill
   ledger (closed positions zero their exit/price facts today). A *concept*, not
   a new primitive.

Small hygiene nits also left for a P2 pass: a single buffer-size constant, and
module docstrings for `base_backtest.py` / `backtest/utils.py`.

## Cross-cutting constraints

- **Parity by construction** is non-negotiable: any widening must preserve
  "same strategy code both environments; only the venue fills differ," guarded
  by deterministic event-replay golden tests.
- **Adjusted-bar / no-lookahead discipline** continues to apply to whatever
  data type is added.
- **Boring first:** a new capability ships in its simplest form, then broadens
  (bars before ticks before books) — never the reverse.
