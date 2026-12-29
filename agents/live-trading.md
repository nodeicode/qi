# Live trading — `quant.live.trader` (spec `live-trading`)

The live trader (`UnifiedTrader`) is a **thin venue orchestrator**: it
resolves each declared strategy to a `Venue` and starts one
`strategy.run(venue, stop=...)` per strategy as a task on a single shared
event loop — the strategy's own `fetch` loop drives the decisions, and a run
that is waiting for a bar holds no thread; there is no engine tick and nothing
polls a strategy. The venue is the self-contained live execution context (broker
auth + data sourcing + account access + ordering + session), so the trader
holds no broker objects, data handlers, wallets, or session trackers.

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
3. **The pipeline takes no portfolio.** `StrategyBase` has no `portfolio` /
   `data_handler` inputs; it sources the account snapshot from the venue on
   every frame (`venue.reconstruct_portfolio`). Neither the trader nor the
   backtester hands the strategy a portfolio.
4. **Session comes from the venue.** `StrategyBase._session_allows` gates
   each frame on the venue's session calendar (`is_open_at`), bypassed for
   daily-or-longer cadences. There is no separate `MarketSchedule`.
5. **Account reads come from the venue per frame.** The venue memoizes
   `reconstruct_portfolio()` (keyed by `now`, thread-safely);
   `StrategyBase._portfolio_view` reads that snapshot on every frame. A fill
   reconciled with the broker appears on the next frame's reconstruction
   (frames are bar-driven, so this matches scheduling).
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
  through the venue (no pipeline-held portfolio).

## Extension points

- **New live venue** — implement the `Venue` protocol and own its auth (client
  ledger), data source, account access, ordering, and session; register it so a
  strategy's `config.venue` resolves to it. The trader builds one per declared
  id.
- **Per-venue data source** — attach any `DataSourceProtocol` to the venue;
  the strategy's `fetch` reads bars from `venue.data_source`.
- **Custom schedule** — a venue's `CalendarProtocol.open_close_for(on)` is the
  per-venue session gate (`StrategyBase._session_allows`); a strategy author
  owns finer cadence inside `fetch`.
- **Account reader / fill pricing** — inject an account reader and/or a fill
  resolver into the live venue; the broker remains the source of truth.

## Verify

`uv run pytest quant/tests/live` — trader core, config-sync, strategy-loader,
broker-parity, e2e flow, account reconstruction, and import-placement tests —
plus the core suite (`uv run test`).