# Proposal

## Why

`quant/live/trader.py` (`UnifiedTrader`) is the one live module that is not
built on the closed primitive set. It hard-codes a single shared
`AlpacaDataHandler`, a single shared `AlpacaVenue` (it even **raises at boot**
if two strategies declare different venues), a single `MarketSchedule` that
duplicates the venue's own session/calendar seam, and a single shared
`Portfolio` that it wires separately into every engine and execution client.
It reaches into `self.data_handler.clients` — reading *trading accounts* out
of a *data* object — and it maintains a parallel `active_positions` mirror
that duplicates the already-persisted `Portfolio` snapshot. The engine is
asked to source all broker/account/data concerns from scattered singletons on
the trader, instead of from the venue.

None of this matches how the primitives already work. The `Venue` primitive is
already the single swappable unit a strategy trades through (session +
`data_source` + `execution_client`); the engine already accepts
`data_handler=None` and falls back to `venue.data_source`, gates on
`venue.allows_entry_at`, and submits to `venue.execution_client`. The
ingredients are all present; `trader.py` just does not compose them, and the
`Venue` does not yet own the last two concerns a self-contained live context
needs: **broker auth** and **the portfolio** behind its fills.

This change makes the **`Venue` the self-contained live execution context** —
owning broker auth (the client ledger), data sourcing (historical + live
streaming), ordering (execution client), a portfolio, and its session — and
turns `UnifiedTrader` into a thin orchestrator that resolves each declared
strategy to a venue and runs the shared engine through it. A strategy's live
execution is then a truthful preview of its backtest on any venue, at any
count of venues/handlers.

## What Changes

- **The venue owns the live context, including account access.** `Venue` (and
  `AlpacaVenue` concretely) gains broker **auth** (a `clients` ledger of
  `TradingClient`s built from configured keys) and **account/portfolio
  access**: it reads the real account (broker positions + cash) and derives a
  Qi `Portfolio` object from that state on demand. It already owns
  `data_source`, `execution_client`, and its session/calendar. The broker
  client ledger construction moves out of `AlpacaDataHandler` (which becomes
  data-only); the venue binds data source, calendar, execution client, and
  account access together once, so no holder of a venue needs a broker
  object, a data handler, or a separately-injected wallet.
- **The engine takes no portfolio input.** The engine obtains the author-body
  account view from the venue's account/portfolio access each tick (`venue`
  reconstructs a Qi `Portfolio` from account state) and serves data from
  `venue.data_source`; it no longer accepts a `portfolio` from the host.
- **Per-strategy venue resolution.** Drop the "conflicting venues raise" boot
  guard. `UnifiedTrader` builds one venue per declared venue id, shared
  across the strategies that trade it, and dispatches each strategy through
  its own venue. Different venues run concurrently in one trader.
- **Delete the duplicate session tracker.** `MarketSchedule` is removed; the
  trader gates on `venue.is_open_at(now)` and the engine gates entry on
  `venue.allows_entry_at` — the single venue session surface.
- **Delete the duplicate mirror and the local-state file.** `active_positions`,
  `_live_position_dict`, the legacy live-position save/restore path, and the
  trader's local-state persistence (`STATE_FILE`, `_save_state`,
  `_load_local_state`, and the per-tick write) are removed. The broker account
  via the venue's account access is the sole source of open + settled
  positions; no `trader_state.json` snapshot is read or written by the live
  trader.
- **Import hygiene.** Accidental function-level imports are hoisted; the two
  deliberate lazy imports (SSM boto3, otel monitor) stay inline with a
  comment; ruff `PLC0415` is enabled so future accidental inline imports are
  caught.
- **Robust tests.** New multi-venue / multi-handler / venue-owned-portfolio
  recovery / session-gate / import-placement tests guard the refactor.

## Capabilities

### New Capabilities

- `live-trading`: The live trader as a thin venue orchestrator — resolving
  each declared strategy to a venue and running the shared engine through it;
  gating ticks on the venue session; recovering account state from the
  venue's account access (no local snapshot file); keeping module imports
  deliberate. Owns the `UnifiedTrader` runtime and its invariants.

### Modified Capabilities

- `venue`: The venue gains ownership of broker **auth** (client ledger) and
  **account/portfolio access** (reads the real account and derives a Qi
  `Portfolio`), alongside its existing data source, execution client, and
  session — it is the one self-contained live context a strategy trades
  through.
- `decision-engine`: The engine takes no portfolio input; it derives the
  author-body account view from the venue's account/portfolio access and
  serves data from the venue each tick.

## Impact

- `quant/src/quant/venue/base.py` — `BaseVenue`/`Venue` expose an optional
  `portfolio` (and the auth-ledger concern is concrete on live venues).
- `quant/src/quant/venue/alpaca.py` — `AlpacaVenue` owns auth (trading
  clients), the account reader, data source, calendar, and execution client
  (self-wiring in its constructor from optional injections) and derives a Qi
  `Portfolio` from account state.
- `quant/src/quant/data/data_handler.py` — trading-client ledger construction
  moves out; `AlpacaDataHandler` becomes data-only (keeps data-side clients,
  cache, streams, `get_data`).
- `quant/src/quant/live/strategy_loader.py` — validates `client_name` against
  a client ledger handed in by the trader (from the venue), not
  `data_handler.clients`; signature updated.
- `quant/src/quant/core/engine.py` — `process_strategy`/warmup source
  portfolio + data from the given venue (falling back when absent).
- `quant/src/quant/live/trader.py` — the core refactor to a thin
  orchestrator.
- `quant/src/quant/live/market_schedule.py` — deleted (and its unit test
  removed/rewritten against the venue session surface).
- `quant/src/quant/live/protocols.py` — `LivePositionDict`/`is_live_position`
  removed if no longer referenced; `quant/utils/positions.py` follow-ons.
- `quant/tests/live/*` — update and extend (existing e2e/core/multi-strategy/
  broker-parity tests rewritten off `active_positions`; new multi-venue /
  venue-owned-portfolio recovery / session-gate / import tests added).
- `pyproject.toml` — enable `PLC0415` under `[tool.ruff.lint.select]`.
- Docs: `docs/deployment.md`, `docs/quickstart.md`, and a live-trading agent
  doc (`agents/live-trading.md`, added to the AGENTS.md index).

Out of scope: option/other-asset execution; engine/venue pipeline topology
changes beyond sourcing portfolio/data from the venue; scheduler redesign.