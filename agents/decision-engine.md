# Strategy run — `StrategyBase.run` (spec `decision-engine`)

The one place Qi is opinionated: every trading decision flows through
`StrategyBase.run(venue, source)` — **shared byte-for-byte by backtest and
live**. `run` owns the whole pipeline: it consumes the settled frames the
strategy's `fetch` published into a per-strategy queue, gates each frame by the
venue's session calendar, drives the author body `decide(data, portfolio)`,
submits the returned typed `Order` items to the venue's execution client, and
appends a deterministic decision record. The venue is the only seam that
differs between backtest and live — the parity guarantee: research results are
truthful previews of live behavior.

There is no separate engine object; the strategy IS the pipeline.

## The one decision flow

For one delivery stamp at `now` through the wired `venue`, `run` does, in order:

1. **Publish — the strategy's `fetch(now, venue)`.** The data entry owns the
   cadence: it decides when and what to publish into the per-strategy queue.
   Bar-aligned strategies use `next_closed(feed, now)` — the
   `closed_bar_asof(now, cadence)` boundary in `quant.utils.time` — publish
   the closed adjusted window read through the venue's data source, then
   record the delivered boundary per feed via `advance_closed(feed,
   boundary)` (a failed read stays unrecorded and is re-offered next call);
   an empty publish means "not due" and is a no-op.
2. **Drain — gate by the venue session.** Each published frame is gated by the
   venue session (`venue.is_open_at`) for intraday cadences; daily-or-longer
   bars (`is_daily_cadence`, exact `1d`/`1wk`/`1mo` membership in
   `quant.utils.time`) represent their whole trading session and are never
   session-gated.
3. **Author body — `decide(data, portfolio)`.** The single decision function:
   evaluates the portfolio's open positions for exits and generates entries
   from the published data, sized from instrument contract facts + the injected
   read-only portfolio (see `agents/portfolio.md`). Returns typed `Order`
   items only — an exit/reduce is already an opposite-side `Order` the author
   built.
4. **Submit to the venue.** Every typed `Order` is submitted as-is to
   `venue.execution_client.submit(order, now=..., cadence=...)` — the fill
   clock is venue-owned, never derived on the run path. A returned fill is
   reported per item (`None` for a rejected/gated order).
5. **Append the decision record.** `strategy.records` grows one record per
   dispatched frame (`now`, feed key, decision records, fill records) with no
   wall-clock timestamps — replay of (state + frame stream + venue effects)
   reproduces identical decisions.

`backfill(venue)` is a best-effort, **off-path** warm start: it reads the
declared feeds' lookback windows through the venue's data source
(`get_data(feed, start, end)`) so the first live run after market open serves
from a backfilled store; it emits no decision-path monitor events, and a
failure just means the first run runs cold.

## Invariants (do not break without discussion)

1. **One deterministic entry point.** All decisions flow through
   `StrategyBase.run(venue, source)` in both environments. For identical
   (strategy, config, frame stream, venue behavior) the run MUST produce
   identical decisions — no wall clock, iteration order, or environment
   dependence. Guarded by the two-process golden replay / golden-regression
   tests and the deterministic backtest fixture.
2. **Strategy-owned cadence.** Cadence is the strategy's own: `fetch` decides
   when and what it publishes — closed-bar alignment
   (`next_closed`) is a choice the strategy makes, never a mandate. The venue
   session calendar still gates each dispatched run; no ad-hoc clocks or
   intra-`decide` data fetches on the run path.
3. **Adjusted-bar invariant.** Decision frames are built from adjusted bars in
   both environments. `Raw_Close` is backtest-only execution; it is never
   readable on the live decision path.
4. **Typed decisions, no signal strings.** The author body returns typed
   `Order` items only (`make_order`, from `quant.order`) — an exit/reduce is
   an opposite-side `Order` sized by the author from the open position. There
   is no signal-string driver and no three-method indicator/signal/manage
   contract anywhere on the run path.
5. **Read-only portfolio injection.** `run` hands `decide` a `read_only()`
   portfolio view (equity, exposure, open positions, metrics) sourced from the
   venue's account access — never a mutator. Fills are venue-owned and flow
   through `Portfolio.apply_fill`, the only way state changes.
6. **Pure helpers, one impure boundary.** Sizing/exit logic lives in the author
   body and `quant.strategies` helpers (pure); the only impure boundary is the
   data fetch behind `get_data(feed, ...)` (deterministic in backtest by
   construction) and the venue's execution client.

## Where decisions live

| Concern | Home |
|---|---|
| Pipeline ownership (fetch → gate → decide → submit → record) | `StrategyBase.run` (`quant.core.strategy`) |
| Data entry / cadence | `strategy.fetch(now, venue)` + `next_closed` (`quant.utils.time`) |
| Author body (entries + exits) | `strategy.decide(data, portfolio)` |
| Session gate | `venue.is_open_at` / `is_daily_cadence` (`quant.utils.time`) |
| Closed adjusted bars | `get_data(feed, start, end)` through the venue's `data_source` |
| Warm start (off-path) | `backfill(venue)` |
| Decision submission | `venue.execution_client.submit(order, now=..., cadence=...)` |
| Decision record | `strategy.records` |
| Environment boundary | `Venue` protocol (`quant.venue.base`) — execution client is the fill seam |

## Quickstart — the decision path offline

The reference is `quant.strategies.example_equity` (`strategies/example_equity/
strategy.py`): a `StrategyBase` declaring a SPY bars feed and venue
`"backtest"`, whose `fetch(now, venue)` publishes the just-closed window and
`decide(data, portfolio)` exits positions whose risk hit then buys on a
fast/slow MA cross. The backtester (`quant.backtest.Backtester`) resolves the
declared venue, seeds the offline `BacktestDataHandler`, and per closed-bar
stamp drives `StrategyBase.run(venue, [ts])` synchronously — the venue's
execution client simulates fills into the shared `Portfolio`. See
`docs/quickstart.md` for the runnable offline example and
`agents/strategy-sdk.md` for the authoring surface.

The same `run` is spawned live by the trader (`quant.live.UnifiedTrader`) as a
self-driving loop per strategy; only the venue differs.

## Extension points

- **New strategy**: subclass `quant.core.strategy.StrategyBase`, declare
  `config`/`instruments`/`feeds`/`venue`, implement `fetch(now, venue)` and
  `decide(data, portfolio)`, and add one registry line. Nothing else changes;
  session gating, venue submission, and position accounting already hold.
- **New data source**: implement `DataSourceProtocol.get_data(feed, start,
  end)`; the run stays deterministic as long as bars are adjusted (see
  `agents/data-access.md`).
- **Observability**: pass `monitor_emit=` — the run path is telemetry-neutral
  (identical decisions, emits nothing) except the explicit `FETCH` span around
  the strategy's data entry and the `DECIDE` span around the author body (see
  `agents/observability.md`).
- **New venue**: implement the `Venue` protocol / subclass `BaseVenue` with an
  `execution_client`; divergences between backtest and live are then
  attributable only to your venue, not the run path.
