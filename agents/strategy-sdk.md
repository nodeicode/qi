# Strategy authoring — the declarative surface (spec `strategy-sdk` / `strategy-authoring`)

A strategy is **one class + one registry line**, and it runs byte-for-byte
identical in backtest and live because it only ever faces the shared engine in
`quant.core.engine.TradingEngine`. You never write a backtest loop or a live
loop; you declare what you trade and implement the single author body
`decide(events, portfolio)`, and the typed node pipeline does the rest. The
public reference is `example_equity` (`quant.strategies.example_equity`).

## Invariants (do not break without discussion)

1. **Declarative surface, one author body.** A strategy declares typed
   `instruments`, typed `subscriptions` (`(instrument, datatype, cadence)`),
   and a `venue` id on its `config` (a `BaseStrategyConfig` subclass) and
   implements `decide(events, portfolio) -> list[Order]`. The
   engine REJECTS a strategy whose `config` is not a `BaseStrategyConfig`, or
   whose `venue` is not registered, at construction (spec scenario). The
   legacy 3-method contract (`calculate_indicators` / `generate_signals` /
   `manage_trade`) does not exist anywhere in the SDK.
2. **Config is the contract.** `config` MUST subclass `BaseStrategyConfig`; an
   invalid config (wrong type, or a bad field value) fails at strategy/engine
   construction — never silently at decision time (spec scenario).
3. **Decisions are typed and clock-free.** `decide` returns typed `Order`
   items only (built with `quant.order.make_order`) — an exit/reduce is an
   opposite-side `Order` sized by the author from the open position. No signal
   strings, no untyped items (rejected loudly). Scheduling is
   per-subscription cadence on closed bars plus the venue session calendar
   (`config.node_bodies` may declare a custom `DetermineDue` rule); no
   intra-body data fetches, no ad-hoc clocks.
4. **Adjusted bars only.** Decision frames are adjusted bars in both
   environments. `Raw_Close` is backtest-only execution, never readable on the
   live decision path.
5. **Sizing is strategy-owned.** The author body sizes from instrument
   contract facts + the injected read-only portfolio (see
   `quant.strategies.sizing` helpers); no engine- or registry-owned sizing
   exists.

## Extension points (spec `strategy-authoring`)

The node pipeline's spines are pinned and identical in backtest and live.
Strategies may replace the *bodies* of the replaceable nodes via config:

- **`config.node_bodies = {"DetermineDue": rule}`** — a custom scheduling
  rule (pure function of subscriptions, now, venue calendar, last-delivered).
- **`config.data_adapters = [adapter, ...]`** — non-subscription data feeds
  shaped into the typed `Events` surface (`events.data(feed)`).

The venue-session gate (`GateBySession`) is pinned and never replaceable — a
strategy cannot schedule around a closed market.

## Add a strategy (recipe)

1. Subclass `quant.strategies.base.Strategy` (or satisfy the structural
   `StrategyProtocol`) and declare `name`, `config`, `instruments`,
   `subscriptions`, `venue`.
2. Implement `decide(events, portfolio)` — evaluate the portfolio's open
   positions for exits (opposite-side `Order`s), generate entries from the
   due bars, size from instrument facts + the portfolio, and return typed
   `Order` items.
3. Register it: `STRATEGY_REGISTRY["my_strategy"] = MyStrategy` (built-in
   registry) or the `quant.strategies` entry-point group — one line, no fork.

See `example_equity/strategy.py` and `docs/extensibility.md`.
