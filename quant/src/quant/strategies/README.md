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
> handlers your strategy is constructed with; a venue never serves market
> data. See [`quant/core/README.md`](../core/README.md) for the run diagram.

## 1. Directory Structure

Each strategy is a self-contained package (directory) with an `__init__.py`
and a main implementation file (e.g., `strategy.py`).

```text
quant/strategies/
└── my_strategy_name/
    ├── __init__.py      # Exports the Strategy class
    ├── strategy.py      # Contains logic
    └── config.py        # Optional: the strategy's own config dataclass
```

## 2. Surface

A strategy subclasses `quant.core.StrategyBase` (the one strategy base,
exported from `quant.core`) and declares:

- `name` — registry key / log prefix;
- `config` — the strategy's own config object: its own dataclass (no base
  class is required) with whatever fields its body reads, assigned by the
  subclass (`self.config = ...`). Nothing in the engine reads it, so the field
  names are yours; a host that wants a research run to match live fills passes
  the values it needs to `Backtester` explicitly (`initial_capital`,
  `preload_days`, `data_delay`, `slippage`);
- `venue` — a registered venue id, passed to the base constructor
  (`super().__init__(venue=...)`) or declared as a class attribute, and
  validated there;
- `instruments` — typed instruments the strategy trades, if its body reads
  `self.instruments`; the base never sets or checks that attribute.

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
  owns that handler and receives it through its own constructor
  (`def __init__(self, config=None, *, bars: Any = None)`), storing it on
  whatever attribute reads best — and taking **several** parameters when you
  need several series (bars from one, quotes from another, a reference series
  from a third); nothing requires them to share an interface. `StrategyBase`
  itself has no data slot, so a strategy that reads nothing takes neither the
  parameter nor a handler. A strategy that does read must raise its own clear
  error when it was constructed without one. `venue` is taken for the session
  gate and order submission only — it never serves data, so never read bars
  through it.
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
is declared up front — the series is named at each read call, and the host
builds one handler per data role and constructs every strategy with the named
map.

## 4. Registry entry: how a host builds your strategy

One registry line registers the class under its name:

```python
register_strategy("my_strategy", MyStrategy)
```

A generic host must build the class itself, so a strategy
that takes a data handler adds the construction instruction as well:

```python
register_strategy(
    "my_strategy",
    MyStrategy,
    build=lambda env: MyStrategy(env.config, bars=env.handlers["bars"]),
)
```

`env` is the small environment object the host defines — an object carrying
`handlers` (role a strategy reads, e.g. "bars" or "quotes", mapped to the
handler the host built for it), `client_name` and `config`. Qi defines no such
type: `BacktestEnv` is the backtest driver's, and a live host passes its own. A
strategy with several handlers names each role:

```python
register_strategy(
    "my_strategy",
    MyStrategy,
    build=lambda env: MyStrategy(
        env.config,
        bars=env.handlers["bars"],
        quotes=env.handlers["quotes"],
    ),
)
```

The builder returns a fully constructed instance; no host inspects or patches
it afterwards. The registry is a construction instruction, not a data
interface: the strategy never sees it, and a role the host did not provide
fails the build loudly instead of reading nothing. A strategy that needs
nothing injected registers without `build=` and is constructed with no
arguments.

## 5. Example

`quant/strategies/example_equity/` is the canonical reference: a 1h SPY
moving-average crossover implementing exactly the surface above. Model new
strategies on it.
