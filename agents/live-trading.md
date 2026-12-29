# Live trading — `quant.live.trader` (spec `live-trading`)

The live trader (`UnifiedTrader`) is a **thin venue orchestrator**: it
resolves each declared strategy to a `Venue` and runs one
`asyncio.run(strategy.run(venue, stop=...))` per strategy in its own worker
thread — the strategy's own `fetch` loop drives the decisions; there is no
engine tick. The venue is the self-contained live execution context (broker
auth + account access + ordering + session) and serves no data; the trader
builds one broker-backed data handler per venue id and binds it to every
strategy that venue serves, so the handlers live on the strategies. The trader
holds no broker objects, wallets, or session trackers of its own.

## Invariants (do not break without discussion)

1. **One venue per declared id.** Strategies are grouped by `config.venue`
   (default `"alpaca"`); one venue instance per distinct id is shared by its
   strategies. Distinct ids are NOT in conflict — they run concurrently.
2. **Handlers are built per venue id and bound to the strategies.** The trader
   owns one handler per data role (`data_handlers`, starting with
   `{"bars": AlpacaDataHandler(clients=...)}`), built once and reused across
   config updates, and hands that named map to its loader. The loader
   constructs each strategy through the builder its registry entry declares, so
   the strategy holds its handlers from construction on. A strategy registered
   without a builder is constructed bare; a strategy that reads but was built
   without a handler raises its own clear error from `fetch`. A venue never
   holds a handler.
3. **The broker account is the source of truth.** Open positions + cash are
   read from the broker via the venue's account access
   (`venue.reconstruct_portfolio()` → a Qi `Portfolio`). No
   `trader_state.json` snapshot is read or written; there is no parallel
   live-position mirror. A persisted `Portfolio` snapshot is a core portfolio
   feature (tested in `test_portfolio.py`) but the live trader does not use it.
4. **The pipeline takes no portfolio.** `StrategyBase` has no `portfolio` /
   `data_handler` inputs; it sources the account snapshot from the venue on
   every frame (`venue.reconstruct_portfolio`). Neither the trader nor the
   backtester hands the strategy a portfolio.
5. **Session comes from the venue.** `StrategyBase._session_allows` gates
   each frame on the venue's session calendar (`is_open_at`), bypassed for
   daily-or-longer cadences. There is no separate `MarketSchedule`.
6. **Account reads come from the venue per frame.** The venue memoizes
   `reconstruct_portfolio()` (keyed by `now`, thread-safely);
   `StrategyBase._portfolio_view` reads that snapshot on every frame. A fill
   reconciled with the broker appears on the next frame's reconstruction
   (frames are bar-driven, so this matches scheduling).
7. **Shutdown stops the handlers it started.** `_stop_streams()` asks every
   handler it built to stop its live ingestion (`stop_streams()`), logging a
   failure without aborting the rest of the shutdown; a handler with no active
   stream is a harmless no-op. Provisioning is lazy and per read, so there is
   no stream basket to keep aligned while running.
8. **Module imports are deliberate.** The trader's only function-level imports
   are the lazy ones (SSM boto3, otel monitor), each annotated
   `# noqa: PLC0415`. The project linter enables `PLC0415`, so accidental
   inline imports are caught.

## Wire-up

- **Venue construction** — `_build_venues()` groups strategies by venue id,
  reuses an already-built venue (same execution client) on config update, and
  constructs new ones via `_build_one_venue` (the `alpaca` venue builds its own
  `LiveExecutionClient` and account access). A venue's execution-client strategy
  basket is resynced to the now-current group.
- **Handler composition** — the trader builds one handler per data role at
  boot (`data_handlers`) and both load paths (boot and config update) hand that
  map to `load_strategies`, whose builders construct each instance with the
  roles it reads.
- **Auth** — `quant.venue.alpaca.build_alpaca_clients()` is the single broker
  client ledger (`paper`/`paper1`/`paper2`/`prod` from env); it is built once
  by the trader, used to validate strategy client keys at load, and handed to
  each venue and to each data handler. `AlpacaDataHandler` is data-only (it
  receives the ledger for option-data reads, not as its own auth).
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
  ledger), account access, ordering, and session — but no data; register it so
  a strategy's `config.venue` resolves to it. The trader builds one per declared
  id.
- **Per-venue data handler** — the trader builds one handler per venue id;
  swap in your own object exposing `kinds` and
  `get_data(instrument, kind, cadence, start, end)` into that role's slot and
  every strategy whose builder asks for the role receives it (see
  `agents/data-access.md`).
- **Custom schedule** — a venue's `CalendarProtocol.open_close_for(on)` is the
  per-venue session gate (`StrategyBase._session_allows`); a strategy author
  owns finer cadence inside `fetch`.
- **Account reader / fill pricing** — inject an account reader and/or a fill
  resolver into the live venue; the broker remains the source of truth.

## Verify

`uv run pytest quant/tests/live` — trader core, config-sync, strategy-loader,
broker-parity, e2e flow, account reconstruction, and import-placement tests —
plus the core suite (`uv run test`).