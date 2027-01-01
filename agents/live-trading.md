# Live trading — the host recipe (spec `live-trading`)

Qi ships **no live runtime and no supervisor**. There is no trader process, no
worker pool and no config poller in the SDK: the SDK is the decision pipeline
plus its primitives, and running a process belongs to the host that embeds it.
`examples/live_host.py` is the reference host — about sixty lines, not an
importable module.

## The recipe

1. **Build the broker clients.** The host reads credentials from its own
   environment or secret store and constructs one `TradingClient` per account.
   `AlpacaVenue` takes that ledger as a required `clients=` argument and never
   reads credentials itself, so auth is visible exactly once, in host code.
2. **Construct the venue** with the ledger and the strategies it serves, and
   **construct the data handler** with it too (the handler is data-only; it
   reads options metadata through the same ledger).
3. **Construct the strategy**, passing the handler it reads
   (`ExampleEquityStrategy(bars=handler)`). A strategy holds its handlers from
   construction on — nothing is attached afterwards, and the base class carries
   no data slot.
4. **Configure telemetry** with `configure_telemetry(loggers=...)`, which
   returns an emit callable or `None` (no exporter configured, or an install
   without the OpenTelemetry SDK). A host that gets one hands it to the
   strategy's monitor hook — `strategy._monitor_emit`, the attribute the base
   passes to every span and record it emits.
5. **Run** `asyncio.run(strategy.run(venue, stop=stop_event))` in the host's own
   loop, re-invoking it because a live `fetch` returns once it is caught up; the
   strategy's watermark keeps each pass to newly closed bars. A `threading.Event`
   set from a signal handler ends the loop, and the host then asks each handler
   it built to stop its live ingestion.

Configuration is step 0 and belongs to the host: whatever a deployment would
keep in a config service it reads itself and applies to the running strategy.
Qi has no config backend to select.

## What the host owns

- **Supervision** — start the loop, re-invoke a run that returned, restart a
  strategy that raised, and stop on a signal (`threading.Event` set from the
  SIGINT/SIGTERM handler in the example).
- **Auth** — read the operator's credentials from the environment or a secret
  store and build the broker clients. The venue never reads credentials.
- **Config** — read whatever store the deployment uses (a local JSON file in
  the example) and apply values onto the running strategy's own config object.
- **Telemetry** — call `configure_telemetry` once and hand the returned hook to
  the strategies; with no exporter configured it returns `None` and every span
  stays a no-op.
- **Shutdown** — close each strategy run and stop its data handler's ingestion
  (`handler.stop_streams()`), so reads fall back to the market-data cache.

## Invariants (do not break without discussion)

1. **One pipeline.** A live run and a backtest run are the same
   `StrategyBase.run(venue)`; only the venue's execution client and the
   handlers the host injected differ.
2. **The broker account is the source of truth.** Open positions + cash are read
   from the broker via the venue's account access
   (`venue.reconstruct_portfolio()` → a Qi `Portfolio`). No
   local portfolio snapshot is read or written on the live path.
3. **Session comes from the venue.** `StrategyBase._session_allows` gates each
   frame on the venue's calendar (`is_open_at`), bypassed for daily-or-longer
   cadences; there is no separate `MarketSchedule`.
4. **A venue serves no data and holds no handler**, and it never reads
   credentials: the host injects both.
5. **Nothing restarts a dead strategy for you.** A worker the host starts and a
   strategy that raises are the host's to observe; the telemetry lane shows the
   gap because the strategy's own spans and records stop.

## Verify

`uv run test -m live` — broker parity (a live run through a mocked broker,
deterministic across runs), account reconstruction from the broker, the venue's
live execution client, and the telemetry lane. Backtest/live agreement is the
capstone `quant/tests/backtest/test_all_primitives_parity.py`.
