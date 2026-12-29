# Strategy authoring — the strategy-driven surface

A strategy is **one class + one registry line**, and it runs byte-for-byte
identical in backtest and live because it only ever faces
`StrategyBase.run(venue)` (`quant.core.strategy`). You never write a backtest
loop or a live loop; you declare what you trade, write a data entry
(`fetch`, an async generator that awaits the `feed` of the handler the host
injected), implement the single author body `decide(data, portfolio)`, and the
base drives the loop. The public reference is `example_equity`
(`quant.strategies.example_equity`).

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
   strings, no untyped items (rejected loudly). Scheduling is event-driven:
   `fetch` yields one frame per item its handler delivers, at the cadence it
   names per call (daily-or-longer always runs; intraday frames are gated by
   the venue session calendar); no intra-body data reads, no ad-hoc clocks,
   nothing to poll. The handler the host injects owns the series and its
   timing — there is no declaration to keep in sync with it.
4. **Adjusted bars only.** Decision frames are adjusted bars in both
   environments. `Raw_Close` is backtest-only execution, never readable on the
   live decision path.
5. **Sizing is strategy-owned.** The author body sizes from instrument
   contract facts + the injected read-only portfolio (see
   `quant.strategies.sizing` helpers); no SDK-owned sizing exists.

## Extension points

The base drives one loop — `run(venue, stop=)` — in backtest and live
identically. The environment differs in two injected things: the **data
handler** the host sets on `strategy.data` (a broker-backed live handler, or a
replay handler over the run window) and the **venue** (its session calendar
gates intraday frames, its execution client fills orders). Strategies extend
the loop in two places:

- **`fetch`** — the strategy-authored data entry (async generator). It awaits
  the handler's `feed` and yields one `Delivered` per item; everything the
  decision body sees comes from those items. A strategy that needs a window
  rather than a stream calls the handler's `get_data`, and one that needs
  something the handler does not offer fails loudly in its own `fetch`.
- **`decide`** — the single author body: exits for open positions, entries,
  and sizing.

There is no node pipeline and no data-adapter seam: the venue session gate is
intrinsic to running a frame, and a strategy cannot schedule around a closed
market.

## Add a strategy (recipe)

1. Subclass `quant.core.StrategyBase` and declare `name`, `config`,
   `instruments`, `venue`.
2. Implement `fetch(venue, *, stop=None, run_start=None)` — an async generator
   that awaits `self.data.feed(instrument, "bars", cadence, lookback=…,
   since=run_start)` and yields one `Delivered(frame, stamp, cadence)` per
   item.
3. Implement `decide(data, portfolio)` — evaluate the portfolio's open
   positions for exits (opposite-side `Order`s), generate entries from the
   delivered frame, size from instrument facts + the portfolio, and return
   typed `Order` items.
4. Register it: `STRATEGY_REGISTRY["my_strategy"] = MyStrategy` (built-in
   registry) or the `quant.strategies` entry-point group — one line, no fork.

See `example_equity/strategy.py` and `docs/extensibility.md`.
