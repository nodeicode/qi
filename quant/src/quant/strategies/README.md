# Strategy Module Standards

How to write a strategy for the Qi SDK. A strategy is **declare + react**: it
declares its typed instruments, data subscriptions, and venue, then implements
one author body `decide(events, portfolio)` that BOTH generates entries and
evaluates the portfolio's open positions for exits. It runs byte-for-byte
identical in backtest and live because it only ever faces the shared engine
(`quant.core.engine.TradingEngine`).

> **Reference:** `example_equity` (`quant.strategies.example_equity`) is the
> canonical, runnable example. The add-a-strategy recipe lives in
> `docs/extensibility.md`; the extension model is `agents/strategy-sdk.md`.

> **Timestamp contract:** strategies never touch timezone logic. Indexes are
> canonical tz-naive UTC (handlers enforce it via `data/_times.py`); a strategy
> only *reads* bar stamps. Pure calendar/bar-clock helpers (`closed_bar_asof`,
> `bar_close_utc`, session clocks) live in `quant.utils.time`.

> **Data contract:** decision frames are **adjusted** bars in both environments;
> `Raw_Close` is backtest-only execution, never readable on the live decision
> path. Data arrives on the engine's bar-driven schedule — a strategy never
> fetches data inside `decide` and never reads an ad-hoc clock.

## What a strategy must provide

A strategy is one class with a `BaseStrategyConfig` subclass. It must declare:

- `config` — a `BaseStrategyConfig` subclass (framework risk/execution fields +
  your own). The engine rejects a non-`BaseStrategyConfig` config at
  construction.
- `instruments` — the typed instruments it trades (`quant.instruments`).
- `subscriptions` — its data subscriptions `(instrument, datatype, cadence)`,
  e.g. `Subscription(instrument, Datatype.BARS, cadence="1h")`
  (`quant.data`).
- `venue` — the registered venue id the strategy's orders route to.
- `name` — a human-readable strategy key.

For convenience, subclass `quant.strategies.base.Strategy`, which provides the
`name` / `instruments` / `subscriptions` / `venue` attributes and validates the
declared venue id at construction.

## The author body — `decide(events, portfolio)`

```python
def decide(self, events, portfolio) -> list:
    """Return typed Order items (entries) and ExitIntent items (exits)."""
    ...
```

- `events` — the typed stream of closed, adjusted bars. `events.bars(symbol)`
  returns the frame for a subscription that closed a bar this tick, or `None`
  for one that did not (**due-only**). `events.bars()` returns the lone frame,
  or a symbol-keyed dict.
- `portfolio` — the injected **read-only** `Portfolio` holding this strategy's
  open positions (`starting_equity`, `cash`, `positions`,
  `open_positions([strategy_name])`, `open_exposure`, PnL reads).
- Return — a list of typed items; empty list means do nothing:
  - `Order` — an entry, built via `make_order(instrument, side, qty, ...)`
    (`quant.order`);
  - `ExitIntent` — a manage-pass exit (`quant.strategies.base.ExitIntent`),
    naming the strategy and the open position.

Sizing is **strategy-owned**: compute the target quantity from instrument
contract facts (lot, multiplier, margin) and the portfolio (`quant.strategies`
`size_equity_lot` / `size_futures_margin`), then build the typed order. There is
no engine- or registry-owned sizing on this surface and no `CAPITAL_PER_TRADE`
routing.

## How the engine drives it

`TradingEngine.process_strategy(strategy, now, venue)` runs one tick, shared by
backtest and live:

```
due subscriptions (cadence advanced at `now`)
   -> closed adjusted bars served into buffers
   -> venue session gate (intraday bars only)
   -> strategy.decide(events, read-only portfolio)   # your author body
   -> typed Order / ExitIntent submitted to the venue's execution client
```

Everything environment-specific lives in the **venue** (simulated fills in
backtest, broker-bound execution client live). Your strategy never knows which
side it is on.

## Directory structure

A strategy is a self-contained package under `quant/strategies/` with an
`__init__.py` that exports the strategy class:

```text
quant/strategies/
└── my_strategy_name/
    ├── __init__.py      # exports the Strategy class
    ├── strategy.py      # the config subclass + author body
    └── ...
```

## Registering a strategy

Built-in strategies resolve by name via `get_strategy(name)`. A plugin
distribution registers under the `quant.strategies` entry-point group (in its
own `pyproject.toml`) with **no SDK change**:

```toml
[project.entry-points."quant.strategies"]
my_strategy = "my_package.strategy:MyStrategyClass"
```

Registry lookup order is built-in first, then entry points; unknown names raise
a `ValueError` listing the available names.

## Style / type hints

- Use Python type hints on all public methods (`decide(...) -> list`, config
  fields, helper signatures).
- Fail fast in `decide`: validate inputs, raise actionable errors on bad state,
  return an empty list rather than a partial decision for conditions you can
  safely skip.
- Keep the author body free of wall-clock and fetch side effects — decisions
  must be a pure function of the delivered bars + the injected portfolio so
  backtest and live stay byte-for-byte identical.