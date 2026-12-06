# quant/core — TradingEngine

The single decision harness shared by **backtest** and **live**. Both the
backtester (`quant.backtest.backtester.Backtester`) and the live trader
(`quant.live.trader.UnifiedTrader`) drive the *same* engine; the only
difference is the **venue** they wire in (simulated fills vs. a broker-bound
execution client). This is the parity guarantee: any behavior that must match
in backtest and live lives here; anything environment-specific lives in the
venue.

## Why

Before `quant/core`, the same decisions (entry gating, signal routing, sizing,
indicator injection, position schema) were implemented independently in the
backtester classes and in `trader.py` — any change had to be mirrored in both
places, and they inevitably diverged. `TradingEngine` centralizes decisions so
research results are truthful previews of live behavior.

## The engine

```python
engine = TradingEngine(
    strategy,                 # a StrategyProtocol (strategy + BaseStrategyConfig)
    data_handler,             # get_data(subscription, start, end); optional —
                              # falls back to the venue's own data source
    monitor_emit=emit,        # optional observability emitter (live)
    portfolio=portfolio,      # optional shared Portfolio (wired by the host)
)
```

`TradingEngine(...)` validates the strategy immediately: `config` must be a
`BaseStrategyConfig` instance, or it raises `TypeError`.

## One tick — `process_strategy(strategy, now, venue)`

This is the single entry point shared verbatim by backtest and live:

1. **Due subscriptions** — the engine resolves the strategy's declared
   `(instrument, datatype, cadence)` subscriptions and advances only those
   whose cadence closed a bar at `now`.
2. **Session gate** — a closed venue session gates intraday decision bars
   (daily-or-longer bars represent their whole session and always run).
3. **Serve closed bars** — each due subscription's closed, adjusted window is
   delivered into the per-subscription buffer.
4. **Author body** — the engine calls `strategy.decide(events, portfolio_view)`
   with a typed `Events` stream and a **read-only** `Portfolio` view.
5. **Submit** — the returned typed `Order`/`ExitIntent` items are submitted to
   `venue` and recorded in the deterministic `engine.transcript`.

`Events` is due-only: `events.bars(symbol)` returns the closed adjusted frame
for a subscription that advanced this tick, or `None` for one that did not.
`events.bars()` with no argument returns the lone frame, or a dict keyed by
symbol. `portfolio_view` exposes `starting_equity`, `cash`, `positions`,
`open_positions([strategy_name])`, `open_exposure`, and PnL read methods.

Decisions are typed items the author body returns:

- `Order` — an entry, built via `make_order(instrument, side, qty, ...)`
  (`quant.order`);
- `ExitIntent` — a manage-pass exit, naming the strategy + the open position
  (`quant.strategies.base.ExitIntent`).

There is **no** legacy 3-method contracted pipeline (`calculate_indicators` /
`generate_signals` / `manage_trade`), no `run_signals`, and no
`call_manage_trade` — those methods do not exist on this engine. Indicators
and sizing are computed inside the author body (`decide`) from the delivered
bars and the injected portfolio.

## Other surface

- **`warmup(now)`** — best-effort, off-path pre-warm of the subscription
  buffers so the first live bar after open is served warm. Runs no decisions,
  emits nothing; a failure just means the first tick runs cold.
- **`submit_decisions(venue, decisions, *, now, cadence)`** — submit a list of
  decision items and report one `Fill` (or `None` for a rejected/gated order)
  per item.
- **`transcript`** — the deterministic decision record (event stream + body +
  venue fills) that the replay/determinism golden tests are pinned to.

## Data seam

The data path is subscription-based: `get_data(subscription, start, end)`
(`quant.venue.base.DataSourceProtocol`, re-exported as `DataHandlerProtocol` in
`quant.core.protocols`). Live uses `quant.data.data_handler.AlpacaDataHandler`;
backtest uses `quant.backtest.backtest_data_handler.BacktestDataHandler`, which
windows pre-loaded frames with no per-bar re-read or re-parse.

Bar-clock/calendar helpers (`closed_bar_asof`, `bar_close_utc`,
session clocks) live in `quant.utils.time`, a leaf module. `quant.core._utils`
holds only internal dispatch + backtest daily-bar trimming, not public helpers.

## More

- `docs/primitives.md` — the counted 8-primitive set (engine is #8).
- `docs/extensibility.md` — add-a-strategy recipe.
- `quant/src/quant/strategies/example_equity/strategy.py` — the reference
  strategy authoring `decide(events, portfolio)`.