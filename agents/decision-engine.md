# Decision engine — `quant.core.strategy.StrategyBase` (spec `decision-engine`)

The strategy base is the one place Qi is opinionated: every trading decision
flows through `StrategyBase.run(venue)`, **shared byte-for-byte by backtest and
live**. `run` consumes the strategy-authored `fetch` async generator (the data
entry: it reads the venue-served bar index and yields one `Delivered(data,
now, cadence)` frame per decision) and per frame gates by session, snapshots
the portfolio from the venue, calls the author body
`decide(data, read_only_portfolio)`, submits the returned typed `Order` items
to the venue's execution client, and appends a deterministic decision record —
streamed to the monitor the instant it is made. The venue is the only seam that
differs between backtest and live — the parity guarantee: research results are
truthful previews of live behavior.

## The one decision flow

For one delivered frame, `_dispatch` does, in order:

1. **Canonicalize the instant.** `now` is coerced to a naive-UTC stamp
   (`_canonical_now`) — the session gate, the fill clock, and every record key
   on the same deterministic instant.
2. **Venue session gate.** Daily-or-longer cadences (`is_daily_cadence` in
   `quant.utils.time`) represent a whole trading session and run regardless of
   wall-clock state; intraday frames are gated on `venue.is_open_at(now)`
   (`_session_allows`). A frame with no cadence is allowed — its producer decided
   the timing. A venue without a session answer allows the dispatch.
3. **Portfolio snapshot from the venue.** `_portfolio_view` reads
   `venue.reconstruct_portfolio(now)` (backtest: the simulation ledger; live:
   the broker account) — or `venue.portfolio`, falling back to a fresh
   `Portfolio(starting_equity=config.INITIAL_CAPITAL)` when the venue has no
   answer. The author body always receives the `read_only()` view (see
   `agents/portfolio.md`) — fills stay venue-owned, so the strategy cannot
   mutate state through it.
4. **Call the author body.** `strategy.decide(data, portfolio)` runs inside the
   `SpanName.DECIDE` span. `data` is one delivered frame — whatever shape the
   strategy's `fetch` yielded (a bar window, a dict of bars + extras, a
   snapshot). A raised body is contained per frame (never mutates the venue or
   portfolio; later frames continue).
5. **Submit typed decisions.** Every returned typed `Order` is routed to
   `venue.execution_client.submit(order)` with `now` / `cadence` forwarded so
   the venue can clock/price a fill in tradable space. An exit/reduce is
   already an opposite-side `Order` the author built, submitted as-is. A venue
   without a client logs and reports `None` — never silently a fill.
6. **Append a deterministic record.** `{now, decisions, fills}` with no
   wall-clock timestamps — replay of (fetch order + body + venue) reproduces
   identical records. The record is streamed to the monitor immediately
   (`_emit_record`, wall-clock `ts` only on the emitted event), and the full
   run's records are returned at the end.

There is no warmup/buffer pre-warm off-path: `fetch` pulls the lookback windows
it needs through the venue as it walks the served bar index (see
`agents/data-access.md`).

## Invariants (do not break without discussion)

1. **One deterministic entry point.** All decisions flow through
   `StrategyBase.run(venue)` in both environments. For identical (strategy,
   config, bar timeline, venue behavior) the pipeline MUST produce identical
   records — no wall clock, iteration order, or environment dependence.
   Guarded by the two-process golden replay / golden-regression tests and the
   deterministic backtest fixture.
2. **Bar-driven scheduling.** `fetch` walks closed bars served through the
   venue and yields one frame per decision; producers own timing — no ad-hoc
   clocks or intra-`fetch` data fetches beyond lookback windows.
3. **Adjusted-bar invariant.** Decision frames are built from adjusted bars in
   both environments. `Raw_Close` is backtest-only execution; it is never
   readable on the live decision path.
4. **Typed decisions, no signal strings.** The author body returns typed
   `Order` items only (`make_order`, from `quant.order`) — an exit/reduce is
   an opposite-side `Order` sized by the author from the open position. There
   is no signal-string driver and no three-method indicator/signal/manage
   contract on the surface.
5. **Read-only portfolio injection.** `decide` receives a `read_only()`
   portfolio view (equity, exposure, open positions, metrics) — never a
   mutator. Fills are venue-owned and flow through `Portfolio.apply_fill`, the
   only way state changes.
6. **Pure helpers, one impure boundary.** Sizing/exit logic lives in the author
   body and `quant.strategies` helpers (pure); the only impure boundary is the
   data fetch behind `venue.get_data(...)` (deterministic in backtest by
   construction) and the venue's execution client.

## Where decisions live

| Concern | Home |
|---|---|
| One pipeline / dispatch / record | `StrategyBase.run` / `_dispatch` (`quant.core.strategy`) |
| Data entry (the strategy's own schedule) | `strategy.fetch` |
| Author body (entries + exits) | `strategy.decide(data, read_only_portfolio)` |
| Session gate + daily-cadence bypass | `_session_allows` / `is_daily_cadence` (`quant.utils.time`) |
| Portfolio snapshot from the venue | `_portfolio_view` → `venue.reconstruct_portfolio()` |
| Records (deterministic + streamed) | `records` / `_emit_record` |
| Decision submission | `_submit` → `venue.execution_client.submit(order)` |
| Environment boundary | `Venue` protocol (`quant.venue.base`) — execution client is the fill seam |

## Quickstart — the decision path offline

The reference is `quant.strategies.example_equity` (`strategies/example_equity/
strategy.py`): a declarative strategy declaring a SPY bars subscription and
venue `"backtest"`, whose `fetch` reads the venue-served bar index and yields
one `Delivered` window per closed 1h bar, and whose `decide(data, portfolio)`
exits positions whose risk hit then buys on a fast/slow MA cross over the
delivered window. The backtester (`quant.backtest.Backtester`) seeds an offline
handler into the venue and runs one
`asyncio.run(strategy.run(venue, run_start=...))` — the venue's execution client
simulates fills into the shared `Portfolio`. See `docs/quickstart.md` for the
runnable offline example and `agents/strategy-sdk.md` for the authoring surface.

The same `StrategyBase.run` drives the live trader (`quant.live.UnifiedTrader`),
which starts one `strategy.run(venue, stop=...)` per strategy as a task on a
single shared event loop, so a run waiting for a bar holds no thread; only the
venue differs.

## Extension points

- **New strategy**: subclass `quant.core.StrategyBase`, declare
  `config`/`instruments`/`venue`, implement `fetch` (data entry) and `decide`
  (author body), and add one registry line. Nothing else changes; bar delivery,
  venue submission, and position accounting already hold.
- **New data source**: implement `DataSourceProtocol.get_data(subscription,
  start, end)`; the pipeline stays deterministic as long as bars are adjusted +
  bar-driven (see `agents/data-access.md`).
- **Observability**: pass `monitor_emit=` — the pipeline is telemetry-neutral
  (identical decisions, emits nothing) except the explicit `SpanName.DECIDE`
  span around the author body and the per-frame record streamed the instant it
  is made (see `agents/observability.md`).
- **New venue**: implement the `Venue` protocol / subclass `BaseVenue` with an
  `execution_client`; divergences between backtest and live are then
  attributable only to your venue, not the pipeline.
