# Strategy Module Standards

This document outlines the requirements for writing strategy modules in
`quant/strategies/`. Every strategy is one class + one registry line, built on
the strategy-driven surface: it declares typed instruments and a venue, writes
a data entry (`fetch`) that reads windows from the handlers the strategy holds
and yields one frame per decision, and implements a single author body
`decide(data, portfolio)` that BOTH evaluates the portfolio's existing
positions for exits and generates entries. The base (`StrategyBase`) drives that one body in
backtest and live identically — there is no engine or node pipeline anywhere
in the SDK.

> **Timestamp contract:** strategies never touch timezone logic. Indexes are
> canonical tz-naive UTC (handlers enforce it via `data/_times.py`); a
> strategy only *reads* `df.index` stamps and may use the pure calendar
> helpers in `quant/utils/time.py` (`closed_bar_asof`, `bar_close_utc`).

> **Architecture note:** All trading decisions flow through
> `StrategyBase.run(venue)` (see `quant/core/strategy.py`). `run` consumes the
> strategy's own `fetch` serially — session gate, author body, venue
> submission, deterministic record — so your strategy never needs to know
> whether it is running live or in backtest. The environment differences are
> the venue object (its session calendar and execution client) and the data
> handlers your strategy holds; a venue never serves market data. See
> [`quant/core/README.md`](../core/README.md) for the run diagram.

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

## 2. Surface

A strategy subclasses `quant.core.StrategyBase` (the one strategy base,
exported from `quant.core`) and declares:

- `name` — registry key / log prefix;
- `config` — a `BaseStrategyConfig` subclass carrying framework risk/execution
  fields plus the declarations (`instruments`, `venue`);
- `instruments` — typed instruments the strategy trades;
- `venue` — a registered venue id (validated at construction).

The author writes two pieces:

```python
async def fetch(self, venue, *, stop=None, run_start=None):
    """Async generator: read deterministic windows from your own handler and
    yield one Delivered(data, now, cadence) per decision."""
    ...

def decide(self, data, portfolio) -> list[Order]:
```

- `fetch` — the strategy-authored data entry; names its series at the call
  site and reads it from a handler the strategy holds,
  `self.bars.get_data(instrument, kind, cadence, start, end)`. Your strategy
  owns that handler: it may take one in its own constructor (`bars=...`) or
  expose the host convention `bind_data(source)`, which the trader and the
  backtester call before the run when the method exists. Keep it on whatever
  attribute reads best — and hold **several** handlers when you need several
  series (bars from one, quotes from another, a reference series from a
  third); each is bound from its own source and nothing requires them to share
  an interface. `StrategyBase` itself has no data slot, so a strategy that
  reads nothing needs neither the constructor argument nor `bind_data`. A
  strategy that does read must raise its own clear error when no handler was
  bound. `venue` is taken for the session gate and order submission only — it
  never serves data, so never read bars through it.
- `decide` — the entire decision logic, run on one delivered frame at a time:
  `data` is the delivered window (closed adjusted bars; `events.bars(symbol)`
  style empty frames no longer exist — the frame itself is what was fetched);
  `portfolio` is the injected read-only portfolio holding this strategy's open
  positions (always a constructed view, never `None`);
- returns typed `Order` items (built with `quant.order.make_order`) — an
  exit/reduce is an opposite-side `Order` sized by the author from the open
  position, reason on `tag` — no signal strings and no separate exit type.

There is no 3-method contract (`calculate_indicators` / `generate_signals` /
`manage_trade`), no `subscriptions` declaration (data is named per-call inside
`fetch`), and no engine-side `evaluate_manage_exit` machinery anywhere in the
SDK.

## 3. How `StrategyBase.run` Drives Your Strategy

`run(venue, stop=)` consumes `fetch` serially, and per delivered frame:

```
1. Session gate        intraday frames gated by venue.is_open_at; daily-or-
                       longer frames always run
2. Decide              YOUR strategy.decide(data, portfolio)
3. Submit              typed Orders -> venue execution client
4. Record              deterministic decision record (no wall-clock stamps)
```

Your strategy participates in steps 1's data production (via `fetch`) and
step 2's decision only. Scheduling is bar-driven: `fetch` yields one frame per
closed bar at the cadence it chooses, read through a handler it holds. Nothing
is declared up front — the series is named at each read call, and the trader
builds one data handler per venue id and binds it to every strategy that venue
serves (through `bind_data` when the strategy defines it).

## 4. Example

`quant/strategies/example_equity/` is the canonical reference: a 1h SPY
moving-average crossover implementing exactly the surface above. Model new
strategies on it.
