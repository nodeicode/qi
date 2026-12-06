# Decision engine — `quant.core.engine.TradingEngine` (spec `decision-engine`)

The engine is the one place Qi is opinionated: every trading decision flows
through `TradingEngine.process_strategy(strategy, now, venue)`, **shared
byte-for-byte by backtest and live**. The engine resolves the strategy's
declared subscriptions, serves closed bars from its per-subscription buffers,
calls the author body `decide(events, read_only_portfolio)`, submits the
returned typed `Order`/`ExitIntent` items to the venue's execution client, and
records a deterministic decision transcript. The venue is the only seam that
differs between backtest and live — the parity guarantee: research results are
truthful previews of live behavior.

## The one decision flow

For one processing tick at `now` through the wired `venue`, `process_strategy`
does, in order:

1. **Resolve declared subscriptions.** Read the strategy's
   `(instrument, datatype, cadence)` list from config (falling back to
   class/instance attributes).
2. **Advance due cadences.** A subscription is due when `closed_bar_asof(now,
   cadence)` (in `quant.utils.time`) is newer than the last bar already
   delivered, or it has never delivered. A subscription that closed no new bar
   at `now` is absent from the tick — manage-only ticks naturally skip (no
   signal fetches).
3. **Venue session gate for intraday bars.** Intraday decision bars outside the
   venue's session hours (`venue.is_open_at`) are skipped. Daily-or-longer bars
   (`is_daily_cadence`, exact `1d`/`1wk`/`1mo` membership in
   `quant.utils.time`) represent their whole trading session and are never
   session-gated.
4. **Serve closed adjusted bars.** Each due subscription's window is served
   through the venue's `data_source` (or the engine's handler)
   `get_data(subscription, start, end)` and cached in a bounded
   per-subscription buffer.
5. **Call the author body.** Build a due-only `Events` stream and call
   `strategy.decide(events, read_only_portfolio)`. `events.bars(symbol)`
   returns the closed adjusted frame for a due subscription or `None` for a
   non-due one; `events.bars()` returns the lone frame, or a symbol-keyed dict
   when several subscriptions advanced. The portfolio view is `read_only()`
   (see `agents/portfolio.md`) — fills remain venue-owned, so the strategy
   cannot mutate state through it.
6. **Submit typed decisions.** `submit_decisions(venue, decisions, *, now,
   cadence)` routes every returned typed `Order` to the venue's
   `execution_client.submit(order)`; each `ExitIntent` is translated into a
   closing typed `Order` (opposite side, open quantity) on the position's
   instrument and submitted. Explicitly-measured with the `SpanName.DECIDE`
   span. A returned fill is reported per item (`None` for a rejected/gated
   order).
7. **Append a deterministic transcript.** `self.transcript` grows one record
   per tick (`now`, strategy, due subscription keys, decision records, fill
   records) with no wall-clock timestamps — replay of (event stream + body +
   venue) reproduces identical decisions.

`warmup(now)` is a best-effort, **off-path** pre-warm of the per-subscription
buffers (seeds the same lookback `decide` reads) so the first live bar after
market open is served from a warmed buffer; it emits no monitor events, and a
failure just means the first tick runs cold.

## Invariants (do not break without discussion)

1. **One deterministic entry point.** All decisions flow through
   `process_strategy(strategy, now, venue)` in both environments. For identical
   (strategy, config, bar timeline, venue behavior) the engine MUST produce
   identical decisions — no wall clock, iteration order, or environment
   dependence. Guarded by the two-process golden replay /
   golden-regression tests and the deterministic backtest fixture.
2. **Bar-driven scheduling.** Cadence is per-subscription — the engine serves
   closed bars at the declared cadence, on closed data `closed_bar_asof(now,
   cadence)`, gated by the venue session calendar for intraday bars
   (`is_daily_cadence` in `quant.utils.time`). No ad-hoc clocks or
   intra-`decide` data fetches on the decision path.
3. **Adjusted-bar invariant.** Decision frames are built from adjusted bars in
   both environments. `Raw_Close` is backtest-only execution; it is never
   readable on the live decision path.
4. **Typed decisions, no signal strings.** The author body returns typed
   `Order` (`make_order`, from `quant.order`) and/or `ExitIntent` (from
   `quant.strategies.base`) items. There is no signal-string driver and no
   three-method indicator/signal/manage contract on the engine.
5. **Read-only portfolio injection.** The engine hands `decide` a
   `read_only()` portfolio view (equity, exposure, open positions, metrics) —
   never a mutator. Fills are venue-owned and flow through
   `Portfolio.apply_fill`, the only way state changes.
6. **Pure helpers, one impure boundary.** Sizing/exit logic lives in the author
   body and `quant.strategies` helpers (pure); the only impure boundary is the
   data fetch behind `get_data(subscription, ...)` (deterministic in backtest
   by construction) and the venue's execution client.

## Where decisions live

| Concern | Home |
|---|---|
| One-tick orchestration / transcript | `TradingEngine.process_strategy` (`quant.core.engine`) |
| Author body (entries + exits) | `strategy.decide(events, read_only_portfolio)` |
| Due-cadence advance + session gate | `_due_subscriptions` / `venue.is_open_at` / `is_daily_cadence` (`quant.utils.time`) |
| Closed adjusted bars | `_serve_window` via `get_data(subscription, start, end)` |
| Off-path buffer pre-warm | `warmup(now)` |
| Decision submission | `submit_decisions(venue, decisions, *, now, cadence)` |
| Environment boundary | `Venue` protocol (`quant.venue.base`) — execution client is the fill seam |

## Quickstart — the decision path offline

The reference is `quant.strategies.example_equity` (`strategies/example_equity/
strategy.py`): a declarative `Strategy` declaring a SPY bars subscription and
venue `"backtest"`, whose `decide(events, portfolio)` exits positions whose
risk hit then buys on a fast/slow MA cross over `events.bars("SPY")`. The
backtester (`quant.backtest.Backtester`) resolves the declared venue, seeds the
offline `BacktestDataHandler`, and per bar calls
`engine.process_strategy(self.strategy, ts, venue)` — the venue's execution
client simulates fills into the shared `Portfolio`. See `docs/quickstart.md` for
the runnable offline example and `agents/strategy-sdk.md` for the authoring
surface.

The same `process_strategy` drives the live trader (`quant.live.UnifiedTrader`,
delegated via `trader.process_strategy` over the live venue); only the venue
differs.

## Extension points

- **New strategy**: subclass `quant.strategies.base.Strategy`, declare
  `config`/`instruments`/`subscriptions`/`venue`, override `decide(events,
  portfolio)`, and add one registry line. Nothing else changes; bar delivery,
  venue submission, and position accounting already hold.
- **New data source**: implement `DataSourceProtocol.get_data(subscription,
  start, end)`; the engine stays deterministic as long as bars are adjusted +
  bar-driven (see `agents/data-access.md`).
- **Observability**: pass `monitor_emit=` — the pipeline is telemetry-neutral
  (identical decisions, emits nothing) except the explicit `SpanName.DECIDE`
  span around the author body (see `agents/observability.md`).
- **New venue**: implement the `Venue` protocol / subclass `BaseVenue` with an
  `execution_client`; divergences between backtest and live are then
  attributable only to your venue, not the engine.