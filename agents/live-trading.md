# Live trading — `quant.live.trader` (spec `live-trading`)

The live trader (`UnifiedTrader`) is a **thin multi-threaded supervisor** of
self-driving strategy loops: it resolves each declared strategy to a `Venue`
and spawns one `StrategyBase.run` loop per strategy across a
`ThreadPoolExecutor`. The venue is the self-contained live execution context
(broker auth + data sourcing + account access + ordering + session), so the
trader holds no broker objects, data handlers, wallets, engine objects, or
session trackers.

## Invariants (do not break without discussion)

1. **One venue per declared id.** Strategies are grouped by `config.venue`
   (default `"alpaca"`); one venue instance per distinct id is shared by its
   strategies. Distinct ids are NOT in conflict — they run concurrently.
2. **The broker account is the source of truth.** Open positions + cash are
   read from the broker via the venue's account access
   (`venue.reconstruct_portfolio()` → a Qi `Portfolio`). No
   `trader_state.json` snapshot is read or written; there is no parallel
   live-position mirror.
3. **The strategy owns the pipeline.** There are no engine objects: each
   strategy self-drives via its inherited `StrategyBase.run` (fetch → venue
   session gate → decide → venue submission → decision record). The trader
   never fetches data, drives a heartbeat, or submits orders itself — final
   order execution is the venue's execution client, reached by each
   strategy's own `run`.
4. **Session comes from the venue.** Each frame is gated inside `run` on
   `venue.is_open_at` / `is_daily_cadence`; there is no separate
   `MarketSchedule`.
5. **No shared mutable state across threads.** Each strategy owns its own
   pub/sub queue and closed-bar cursor; threads share only bounded per-feed
   stores. Producers never run `decide` — each loop is one synchronous
   deterministic unit.
6. **Module imports are deliberate.** The trader's only function-level imports
   are the lazy ones (SSM boto3, otel monitor), each annotated
   `# noqa: PLC0415`. The project linter enables `PLC0415`, so accidental
   inline imports are caught.

## Wire-up

- **Loop supervision** — `start()` spawns one `StrategyBase.run` loop per
  strategy (warm-started via `backfill`) across the shared pool; `stop()`
  stops every loop; `_apply_config_update()` adds/removes/restarts loops on
  config changes (a changed strategy's backfilled spans are invalidated via a
  fresh backfill) without restarting peers.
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
  `Portfolio.apply_fill` machinery; positions are attributed to strategies by
  their declared symbols so an author body can scope
  `portfolio.open_positions(strategy_name)`.
- **Backtest parity** — `BacktestVenue.reconstruct_portfolio()` surfaces its
  execution client's simulation ledger, so both environments read account state
  through the venue (no strategy-held portfolio).

## Extension points

- **New live venue** — implement the `Venue` protocol and own its auth (client
  ledger), data source, account access, ordering, and session; register it so a
  strategy's `config.venue` resolves to it. The trader builds one per declared
  id.
- **Per-venue data source** — attach any `DataSourceProtocol` to the venue;
  the strategy's `fetch` serves bars from `venue.data_source`.
- **Custom schedule** — a venue's `CalendarProtocol.open_close_for(on)` is the
  per-venue schedule; the strategy-run session gate uses it.
- **Account reader / fill pricing** — inject an account reader and/or a fill
  resolver into the live venue; the broker remains the source of truth.

## Verify

`uv run pytest quant/tests/live` — trader-core (no engines, no shared
heartbeat), config-sync, strategy-loader, broker-parity, e2e flow, account
reconstruction, and import-placement tests — plus the core suite
(`uv run test`).
