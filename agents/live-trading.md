# Live trading — `quant.live.trader` (spec `live-trading`)

The live trader (`UnifiedTrader`) is a **thin venue orchestrator** over the
shared decision engine: it resolves each declared strategy to a `Venue` and
runs `TradingEngine.process_strategy(strategy, now, venue)` through it. The
venue is the self-contained live execution context (broker auth + data
sourcing + account access + ordering + session), so the trader holds no broker
objects, data handlers, wallets, or session trackers.

## Invariants (do not break without discussion)

1. **One venue per declared id.** Strategies are grouped by `config.venue`
   (default `"alpaca"`); one venue instance per distinct id is shared by its
   strategies. Distinct ids are NOT in conflict — they run concurrently.
2. **The broker account is the source of truth.** Open positions + cash are
   read from the broker via the venue's account access
   (`venue.reconstruct_portfolio()` → a Qi `Portfolio`). No
   `trader_state.json` snapshot is read or written; there is no parallel
   live-position mirror. A persisted `Portfolio` snapshot is a core portfolio
   feature (tested in `test_portfolio.py`) but the live trader does not use it.
3. **The engine takes no portfolio.** `TradingEngine` has no `portfolio` /
   `data_handler` inputs; it sources account + data from the venue it is given
   each tick. Neither the trader nor the backtester sets `engine.portfolio`.
4. **Session comes from the venue.** The main loop gates each venue on
   `venue.is_open_at(now)`; per-strategy entry is gated inside the engine on
   `venue.allows_entry_at`. There is no separate `MarketSchedule`.
5. **Account reads are once per tick, off the decision path.** The venue
   memoizes `reconstruct_portfolio()` per tick (keyed by `now`, thread-safely);
   the trader refreshes it once per venue before dispatch and the engine reads
   the same snapshot. A fill reconciled with the broker appears on the *next*
   tick's reconstruction (manage passes are bar-driven, so this matches
   scheduling).
6. **Module imports are deliberate.** The trader's only function-level imports
   are the lazy ones (SSM boto3, otel monitor), each annotated
   `# noqa: PLC0415`. The project linter enables `PLC0415`, so accidental
   inline imports are caught.

## Wire-up

- **Venue construction** — `_build_venues()` groups strategies by venue id,
  reuses an already-built venue (same data source + execution client) on config
  update, and constructs new ones via `_build_one_venue` (the `alpaca` venue
  builds its own `AlpacaDataHandler` and `LiveExecutionClient`). A venue's
  execution-client strategy basket is resynced to the now-current group.
- **Auth** — `quant.venue.alpaca.build_alpaca_clients()` is the single broker
  client ledger (`paper`/`paper1`/`paper2`/`prod` from env); it is built once
  by the trader, used to validate strategy client keys at load, and handed to
  each venue. `AlpacaDataHandler` is data-only (it receives the ledger for
  option-data reads, not as its own auth).
- **Account access** — `AlpacaVenue.reconstruct_portfolio(now)` reads broker
  positions/cash via an account reader and maps them through the same
  `Portfolio.apply_fill` machinery (`reconstruct_portfolio_from_account`);
  positions are attributed to strategies by their declared symbols so an author
  body can scope `portfolio.open_positions(strategy_name)`.
- **Backtest parity** — `BacktestVenue.reconstruct_portfolio()` surfaces its
  execution client's simulation ledger, so both environments read account state
  through the venue (no engine-held portfolio).

## Extension points

- **New live venue** — implement the `Venue` protocol and own its auth (client
  ledger), data source, account access, ordering, and session; register it so a
  strategy's `config.venue` resolves to it. The trader builds one per declared
  id.
- **Per-venue data source** — attach any `DataSourceProtocol` to the venue;
  the engine serves bars from `venue.data_source`.
- **Custom schedule** — a venue's `CalendarProtocol.open_close_for(on)` is the
  per-venue schedule; the trader gates on the venue's session.
- **Account reader / fill pricing** — inject an account reader and/or a fill
  resolver into the live venue; the broker remains the source of truth.

## Verify

`uv run pytest quant/tests/live` — trader core, config-sync, strategy-loader,
broker-parity, e2e flow, account reconstruction, and import-placement tests —
plus the core suite (`uv run test`).