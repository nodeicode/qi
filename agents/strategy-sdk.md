# Strategy authoring — the fetch/decide/run surface (spec `strategy-sdk` / `strategy-authoring`)

A strategy is **one class (fetch/decide/run) + one registry line**, and it runs
byte-for-byte identical in backtest and live because it only ever faces the
shared `StrategyBase.run` loop. You never write a backtest loop or a live loop;
you declare what you trade, implement the data entry `fetch` and the single
author body `decide`, and inherit `run`. The public reference is
`example_equity` (`quant.strategies.example_equity`).

## Invariants (do not break without discussion)

1. **Declarative surface, one class.** A strategy subclasses
   `quant.core.strategy.StrategyBase` and declares typed `instruments`, typed
   `feeds` (each a `Feed(venue, symbol, datatype, cadence)` identity), and a
   `venue` id on its `config` (a `BaseStrategyConfig` subclass). Construction
   REJECTS a strategy whose `config` is not a `BaseStrategyConfig`, whose venue
   is not registered, or that is missing `fetch` or `decide` (naming what is
   missing). The legacy 3-method contract (`calculate_indicators` /
   `generate_signals` / `manage_trade`) does not exist anywhere in the SDK.
2. **Config is the contract.** `config` MUST subclass `BaseStrategyConfig`; an
   invalid config (wrong type, or a bad field value) fails at strategy
   construction — never silently at decision time (spec scenario).
3. **The strategy owns its cadence.** `fetch(now, venue)` decides when and what
   it publishes into the per-strategy queue (bar alignment via `next_closed` /
   `closed_bar_asof` is one option, not a mandate). An empty publish means not
   due and is a no-op. The venue session calendar still gates each dispatched
   run; no intra-body data fetches, no ad-hoc clocks.
4. **Decisions are typed and clock-free.** `decide(data, portfolio)` returns typed
   `Order` items only (built with `quant.order.make_order`) — an exit/reduce is
   an opposite-side `Order` sized by the author from the open position. No
   signal strings, no untyped items (rejected loudly).
5. **Adjusted bars only.** Decision frames are adjusted bars in both
   environments. `Raw_Close` is backtest-only execution, never readable on the
   live decision path.
6. **Sizing is strategy-owned.** The author body sizes from instrument
   contract facts + the injected read-only portfolio (see
   `quant.strategies.sizing` helpers); no engine- or registry-owned sizing
   exists.
7. **`run` is inherited, not overridden.** The pipeline (fetch → session gate →
   decide → venue submission → decision record) lives in `StrategyBase.run` and
   is shared verbatim by backtest and live — never reimplemented.

## Extension points (spec `strategy-authoring`)

The run path is pinned and identical in backtest and live. Strategies extend
through their own data entry and author body:

- **`fetch(now, venue)`** — the sole cadence/data seam: publish the settled
  frames decisions need, at the strategy's own schedule (bar-aligned via
  `next_closed`, time-of-day marks, events, or any other schedule the strategy
  chooses). Non-bar data shapes (a sentiment feed, an economic calendar, an
  account snapshot) are published here as plain data and consumed by `decide`.
- **`decide(data, portfolio)`** — the author body; a pure function of
  (published frame, now, venue, strategy state). Backtest and live run the same
  body over the same frames.

The venue-session gate is pinned and never replaceable — a strategy cannot
schedule around a closed market.

## Add a strategy (recipe)

1. Subclass `quant.core.strategy.StrategyBase` (re-exported as
   `quant.strategies.base.Strategy` for terminal-package imports) and declare
   `name`, `config`, `instruments`, `feeds`, `venue`.
2. Implement `fetch(now, venue)` — for each declared feed whose
   `next_closed(...)` boundary advanced (pure: it never advances the cursor
   itself), read the closed adjusted window through the venue's data source,
   `publish(feed, window, now=now)`, then `advance_closed(feed, boundary)`
   so the cursor records only successfully delivered bars.
3. Implement `decide(data, portfolio)` — evaluate the portfolio's open
   positions for exits (opposite-side `Order`s), generate entries from the
   published data, size from instrument facts + the portfolio, and return typed
   `Order` items.
4. Register it: `STRATEGY_REGISTRY["my_strategy"] = MyStrategy` (built-in
   registry) or the `quant.strategies` entry-point group — one line, no fork.

See `example_equity/strategy.py` and `docs/extensibility.md`.
