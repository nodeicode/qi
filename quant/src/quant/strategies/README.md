# Strategy Module Standards

This document outlines the requirements for writing strategy modules in
`quant/strategies/`. Every strategy is one class + one registry line, built on
the declarative surface (spec `strategy-authoring`): it declares typed
instruments, typed data subscriptions, and a venue, then implements a single
author body `decide(events, portfolio)` that BOTH evaluates the portfolio's
existing positions for exits and generates entries. The engine
(`quant/core/engine.py`) drives that one body in backtest and live identically.

> **Timestamp contract:** strategies never touch timezone logic. Indexes are
> canonical tz-naive UTC (handlers enforce it via `data/_times.py`); a
> strategy only *reads* `df.index` stamps and may use the pure calendar
> helpers in `quant/utils/time.py` (`closed_bar_asof`, `bar_close_utc`).

> **Architecture note:** All trading decisions flow through `TradingEngine`
> (backtest and live instantiate one engine per strategy). The engine runs the
> typed node pipeline — ResolveSubscriptions → DetermineDue → GateBySession →
> ServeData → ShapeEvents → your `decide` → SubmitDecisions → Transcript — so
> your strategy never needs to know whether it is running live or in backtest.
> See [`quant/core/README.md`](../core/README.md) for the full pipeline
> diagram.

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

A strategy subclasses `quant.strategies.base.Strategy` (or satisfies the
structural `StrategyProtocol`) and declares:

- `name` — registry key / log prefix;
- `config` — a `BaseStrategyConfig` subclass carrying framework risk/execution
  fields plus the declarations (`instruments`, `subscriptions`, `venue`);
- `instruments` — typed instruments the strategy trades;
- `subscriptions` — `(instrument, datatype, cadence)` data subscriptions;
- `venue` — a registered venue id (validated at construction).

The author body is the entire decision logic:

```python
def decide(self, events, portfolio) -> list[Order]:
```

- `events` — closed adjusted bars for the due subscriptions (`events.bars(symbol)`
  is an empty frame, never `None`, when the symbol is not due this tick; adapter
  feeds read via `events.data(feed)`);
- `portfolio` — the injected read-only portfolio holding this strategy's open
  positions (always a constructed view, never `None`);
- returns typed `Order` items (built with `quant.order.make_order`) — an
  exit/reduce is an opposite-side `Order` sized by the author from the open
  position, reason on `tag` — no signal strings and no separate exit type.

There is no 3-method contract (`calculate_indicators` / `generate_signals` /
`manage_trade`), no signal-string routing, and no engine-side
`evaluate_manage_exit` machinery anywhere in the SDK.

## 3. How `TradingEngine` Calls Your Strategy

`TradingEngine.process_strategy(strategy, now, venue)` runs one full tick per
strategy, per cycle (live) or per bar (backtest), over the node pipeline:

```
1. ResolveSubscriptions   declared (instrument, datatype, cadence) list
2. DetermineDue           cadence-advanced (or custom-rule) due subscriptions
3. GateBySession          venue session calendar (pinned, non-replaceable)
4. ServeData              closed adjusted bars via get_data(subscription, ...)
5. ShapeEvents            typed Events + injected read-only portfolio
6. Decide                 YOUR strategy.decide(events, portfolio)
7. SubmitDecisions        typed Orders → venue execution client
8. Transcript             deterministic decision record
```

Your strategy participates in step 6 only. It may also declare a custom
scheduling rule (`config.node_bodies = {"DetermineDue": rule}`) and data
adapters (`config.data_adapters = [...]`) — see `docs/extensibility.md`.

## 4. Example

`quant/strategies/example_equity/` is the canonical reference: a 1h SPY
moving-average crossover implementing exactly the declarative surface above.
Model new strategies on it.
