# Strategy authoring — the strategy-driven surface

A strategy is **one class + one registry line**, and it runs byte-for-byte
identical in backtest and live because it only ever faces
`StrategyBase.run(venue)` (`quant.core.strategy`). You never write a backtest
loop or a live loop; you declare what you trade, write a data entry
(`fetch`, an async generator that pulls windows through the venue), implement
the single author body `decide(data, portfolio)`, and the base drives the
loop. The public reference is `example_equity` (`quant.strategies.example_equity`).

## Invariants (do not break without discussion)

1. **One surface, one author body.** A strategy declares typed `instruments`
   and a `venue` id on its `config` (a `BaseStrategyConfig` subclass) and
   implements `fetch` (yields one `Delivered(data, now, cadence)` per
   decision) + `decide(data, portfolio) -> list[Order]`. The base REJECTS a
   strategy whose `config` is not a `BaseStrategyConfig`, or whose `venue` is
   not registered, at construction. The legacy 3-method contract
   (`calculate_indicators` / `generate_signals` / `manage_trade`) does not
   exist anywhere in the SDK.
2. **Config is the contract.** `config` MUST subclass `BaseStrategyConfig`; an
   invalid config (wrong type, or a bad field value) fails at strategy
   construction — never silently at decision time.
3. **Decisions are typed and clock-free.** `decide` returns typed `Order`
   items only (built with `quant.order.make_order`) — an exit/reduce is an
   opposite-side `Order` sized by the author from the open position. No signal
   strings, no untyped items (rejected loudly). Scheduling is bar-driven:
   `fetch` yields one frame per closed bar at the cadence it names per call
   (daily-or-longer always runs; intraday frames are gated by the venue
   session calendar); no intra-body data fetches, no ad-hoc clocks. Declare
   the subscriptions your `fetch` reads on the config — the live trader unions
   them to open the data streams.
4. **Adjusted bars only.** Decision frames are adjusted bars in both
   environments. `Raw_Close` is backtest-only execution, never readable on the
   live decision path.
5. **Sizing is strategy-owned.** The author body sizes from instrument
   contract facts + the injected read-only portfolio (see
   `quant.strategies.sizing` helpers); no SDK-owned sizing exists.

## Extension points

The base drives one loop — `run(venue, stop=)` — in backtest and live
identically; the venue object is the only environment difference. Strategies
extend the loop in two places:

- **`fetch`** — the strategy-authored data entry (async generator). It builds
  a `Subscription` (existing `quant.data` type) and pulls deterministic
  windows via the venue's `get_data`; everything the decision body sees comes
  from these windows.
- **`venue`** — the venue primitive is the replaceable environment (its
  session calendar gates intraday frames, its data source serves bars, its
  execution client fills orders).

There is no node pipeline, no per-node bodies, and no data-adapter seam:
the venue session gate is intrinsic to running a frame, and a strategy cannot
schedule around a closed market.

## Add a strategy (recipe)

1. Subclass `quant.core.StrategyBase` and declare `name`, `config`,
   `instruments`, `venue`.
2. Implement `fetch(venue, *, stop=None, run_start=None)` — an async generator that pulls
   windows via `venue.get_data(subscription, start, end)` and yields one
   `Delivered(data, now, cadence)` per decision.
3. Implement `decide(data, portfolio)` — evaluate the portfolio's open
   positions for exits (opposite-side `Order`s), generate entries from the
   delivered frame, size from instrument facts + the portfolio, and return
   typed `Order` items.
4. Register it: `STRATEGY_REGISTRY["my_strategy"] = MyStrategy` (built-in
   registry) or the `quant.strategies` entry-point group — one line, no fork.

See `example_equity/strategy.py` and `docs/extensibility.md`.

## Quote-driven strategies (options, spreads, any quoted leg)

A strategy whose fills price from quotes rather than from bar closes uses the
same loop; three seams make it work, and they are standard rather than
per-strategy inventions:

| Need | Seam | Owned by |
|---|---|---|
| Two-sided quotes at a fill instant | `quant.data.QuoteSource.resolve(instrument, asof)` — one at-or-before row per typed instrument; a miss aborts that fill | primitive (`quant/data/options.py`) |
| Real history for research/backtest | `OptionBarQuoteSource` — the on-disk per-contract CBBO cache | primitive (shipped source) |
| Spot at a fill clock | `quant.utils.fills.tradable_close_before(bars, clock)` — last bar closed by the clock | primitive (util) |
| Which contracts to warm | `StrategyBase.quote_universe(bars)` — the candidate legs, declared once; the backtest venue prefetches them off the decision path | hook (base) + strategy supplies the list |
| Multi-leg / grouped order lifecycle | the strategy's own execution client subclassed onto `BacktestExecutionClient` | strategy |

The rule of thumb: *pricing* and *quote selection* are primitives (every strategy
must agree on them); *geometry and group semantics* are the strategy's (each
spread has its own). A strategy package therefore ships the class that declares
its universe plus the execution client that owns its instrument lifecycle, and
prices everything through `quant.data` + `quant.utils`.

## Deployment checklist

- `config.live()` returns the venue variant of the same config (same knobs, live
  venue); the strategy code path is unchanged.
- Every decision-time knob is a config field — no constants hidden in the body —
  so it can be overridden for a paper run or a sweep.
- Gates are causal: no bar stamped at or after the fill clock is read, and any
  trailing statistic is `shift(1)` on its own index.
- The backtest is pinned on **real** quotes (a golden ledger), not only on a stub
  surface, before the strategy is considered deployable.
