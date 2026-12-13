# Strategy Module Standards

This document outlines the requirements for writing strategy modules in
`quant/strategies/`. Every strategy is one class + one registry line, built on
the strategy-owned surface (spec `strategy-authoring`): it declares typed
instruments, typed feeds, and a venue, implements a data entry `fetch(now,
venue)` and a single author body `decide(data, portfolio)`, and inherits the
`run` loop from `quant.core.strategy.StrategyBase` — which drives backtest and
live identically.

> **Timestamp contract:** strategies never touch timezone logic. Indexes are
> canonical tz-naive UTC (handlers enforce it via `data/_times.py`); a
> strategy only *reads* `df.index` stamps and may use the pure calendar
> helpers in `quant/utils/time.py` (`closed_bar_asof`, `bar_close_utc`).

> **Architecture note:** All trading decisions flow through `StrategyBase.run`
> (backtest and live run the identical class — there is no engine). The run
> loop calls your `fetch` at each delivery stamp, then drains the published
> frames through the venue session gate, your `decide`, venue order submission,
> and the decision record — so your strategy never needs to know whether it is
> running live or in backtest. See [`quant/core/README.md`](../core/README.md)
> for the full run-loop walkthrough.

## 1. Directory Structure

Each strategy is a self-contained package (directory) with an `__init__.py`
and a main implementation file (e.g., `strategy.py`).

```text
quant/strategies/
└── my_strategy_name/
    ├── __init__.py      # Exports the Strategy class
    ├── strategy.py      # Contains logic
    └── config.json      # Optional: default configs
```

## 2. Declarative Class Interface

A strategy subclasses `quant.strategies.base.Strategy` (the terminal-package
re-export of `quant.core.strategy.StrategyBase`) and declares:

- `name` — registry key / log prefix;
- `config` — a `BaseStrategyConfig` subclass carrying framework risk/execution
  fields plus the declarations (`instruments`, `feeds`, `venue`), validated at
  construction;
- `instruments` — typed instruments the strategy trades;
- `feeds` — `Feed(venue, symbol, datatype, cadence)` data identities;
- `venue` — a registered venue id (validated at construction).

Two methods define the strategy:

```python
def fetch(self, now, venue) -> None:
```

- `fetch(now, venue)` — the data entry / cadence seam. For each declared feed
  whose bar boundary advanced (`next_closed(feed, now)`), read the settled
  lookback window through the venue's data source (`get_data(feed, start,
  end)`) and `publish(feed, window, now=now)`. An empty publish means not due
  and is a no-op. Cadence is strategy-owned: bar alignment is one option, not a
  mandate.

```python
def decide(self, data, portfolio) -> list[Order]:
```

- `data` — one published frame (closed adjusted bars; empty frame, never
  `None`, when nothing was delivered);
- `portfolio` — the injected read-only portfolio holding this strategy's open
  positions (always a constructed view, never `None`);
- returns typed `Order` items (built with `quant.order.make_order`) — an
  exit/reduce is an opposite-side `Order` sized by the author from the open
  position, reason on `tag` — no signal strings and no separate exit type.

There is no 3-method contract (`calculate_indicators` / `generate_signals` /
`manage_trade`), no signal-string routing, and no engine-side
`evaluate_manage_exit` machinery anywhere in the SDK.

## 3. How the run loop drives your strategy

`StrategyBase.run(venue, source)` — inherited, never reimplemented — runs one
full decision path per strategy:

```
1. fetch(now, venue)     YOUR fetch publishes the settled frames at its cadence
2. session gate          venue.is_open_at gates intraday frames (daily bars run)
3. decide(data, pf)      YOUR decide: entries + exits → typed Orders
4. submit                typed Orders → venue.execution_client
5. record                deterministic decision record (strategy.records)
```

Your strategy participates in steps 1 and 3. The venue session gate is pinned
and non-replaceable; cadence and any non-bar data shapes (a sentiment feed, an
economic calendar) live in your `fetch`.

## 4. Example

`quant/strategies/example_equity/` is the canonical reference: a 1h SPY
moving-average crossover implementing exactly the surface above (fetch/decide).
Model new strategies on it.
