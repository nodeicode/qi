# Strategy Authoring Specification

## Purpose

The declarative strategy surface: a strategy is declare + react. It declares
typed instruments and a venue, owns the data handlers it reads as its own
attributes, and runs a single author-owned body (`decide`) over the frames its
`fetch` yields and the injected, read-only Portfolio. `decide` **replaces both
halves of the legacy pipeline** — it both generates entries (what
`generate_signals` + sizing did) and evaluates existing positions held in the
Portfolio for exits (what `manage_trade` + `evaluate_manage_exit` did). Sizing
is strategy-owned from instrument contract facts + the Portfolio; typed
`Order`s built via `quant.order.make_order(instrument, ...)` are submitted to
the venue.

The one call chain is: `StrategyBase.run(venue)` → `fetch` reads the series it
needs from the handlers the strategy holds and yields one frame per decision →
per frame: session gate → venue portfolio snapshot → `decide(data, portfolio)`
→ the strategy evaluates existing positions AND generates entries → returns
typed `Order`s → orders route to the venue execution client → fills feed the
Portfolio.

## Requirements

### Requirement: Declarative strategy surface

A strategy MUST subclass `quant.core.StrategyBase` and carry the declarative
surface: `name` (registry key / log prefix), `config: BaseStrategyConfig`
with declarative fields (`instruments`, `venue`), plus the two implemented
pieces of the one pipeline — `fetch` (an async generator, the data entry) and
`decide` (the author body). There is no declared subscription set on the
config or the strategy: the series a strategy reads are named at each read
call inside `fetch`. Construction MUST validate the surface: callable
`fetch` and `decide` (naming what is missing), a `BaseStrategyConfig`
instance, and a registered venue id. `Delivered(data, now, cadence)` is the
frame a decision consumes. The 3-method contracted
(`calculate_indicators`/`generate_signals`/`manage_trade`) and its signal
strings MUST NOT appear on this surface.

#### Scenario: Strategy constructs with resolvable declarations
- **GIVEN** a strategy declaring an equity instrument and a venue, with
  `fetch` and `decide` implemented
- **WHEN** it is constructed
- **THEN** the declarations resolve against `quant/venue` and `decide` is
  callable over delivered frames

#### Scenario: No declared subscription is required
- **GIVEN** a strategy that reads one series from one handler
- **WHEN** it is constructed and run
- **THEN** nothing was declared up front — `fetch` named the series at its read
  call — and the strategy still produces its decisions

#### Scenario: Decision body runs over typed data
- **GIVEN** a delivered frame passed to the author body
- **WHEN** `decide` evaluates
- **THEN** it reads the delivered data (adjusted bars only) plus the injected
  `portfolio` and returns typed `Order`s — no exit-intent type, no
  signal-string protocol

#### Scenario: Decide evaluates existing positions for exits
- **GIVEN** the injected `portfolio` holding open positions for this strategy
- **WHEN** `decide` runs
- **THEN** it evaluates those positions (entry price, qty, exposure, holding
  time) over the delivered frame and may return opposite-side `Order`s sized
  at any fraction of the open quantity — the legacy `manage_trade` role is
  folded into `decide`

#### Scenario: An exit closes a position on a delivered frame
- **GIVEN** an open position and the frame the strategy's `fetch` delivers next
- **WHEN** the author body returns an opposite-side `Order` to close or reduce
  it
- **THEN** the pipeline routes the order to the venue — no engine-side
  `evaluate_manage_exit`/`manage_trade` machinery and no exit-intent type are
  invoked

#### Scenario: Exit intent is gone from the surface
- **GIVEN** a strategy body written for the previous `ExitIntent` contract
- **WHEN** its `decide` is inspected
- **THEN** `ExitIntent` is absent from the strategy base — exits and reduces
  are `Order`s only

### Requirement: Sizing is delegated

Sizing MUST be strategy-owned, inside the author body: the strategy computes
its target quantity from instrument contract facts (multiplier, margin, lot,
price precision on the instrument) and the injected read-only Portfolio
(equity, available margin, open exposure, existing positions). No engine- or
registry-owned sizing exists on the decision path
(`SIZING_STRATEGIES`/`size_for_signal`/`size_for_asset` are removed).

#### Scenario: Futures strategy sizes from margin and multiplier
GIVEN a futures strategy with a `FutureInstrument` carrying margin and multiplier
WHEN it sizes an entry
THEN the quantity derives from `instrument` margin/multiplier and the Portfolio's available margin — not a generic capital fraction

#### Scenario: Equity strategy sizes from contract facts
GIVEN an equity strategy with a price-precision/lot instrument and the Portfolio
WHEN it sizes
THEN the quantity respects the instrument's lot/price constraints and available capital

#### Scenario: Size zero means do not trade
GIVEN a sizing result of zero quantity
WHEN the author body finishes
THEN no order is produced for that instrument

### Requirement: Venue is the order seam

The strategy MUST build typed `Order`s through
`quant.order.make_order(instrument, side, qty, ...)` and return them from
`decide(data, portfolio)`; the pipeline MUST submit them to the strategy's
declared venue's execution client. Fill reporting from the venue MUST feed the
Portfolio the strategy reads, and the strategy MUST NOT talk to a broker
client directly.

#### Scenario: Order built on the instrument and submitted to the venue
- **GIVEN** the author body decides to act
- **WHEN** `decide` returns
- **THEN** the order is built via `quant.order.make_order(instrument, ...)`
  and submitted by `StrategyBase` to the declared venue's execution client

#### Scenario: Fill reporting feeds the portfolio
- **GIVEN** a venue fill for a submitted order
- **WHEN** the fill is reported
- **THEN** the Portfolio the strategy reads reflects the fill (open exposure
  grows; filled quantity updates the position schema)

#### Scenario: No broker client in the strategy
- **GIVEN** an author body
- **WHEN** it inspects its imports and attributes
- **THEN** it holds only the venue id/declaration and typed seams — no broker
  SDK object is reachable

### Requirement: Reference strategy — canonical worked example

`example_equity` MUST be the single canonical worked example of this surface
(the reference the SDK, docs, and golden/parity tests use): it reads one series
— closed `1h` `SPY` bars — from the handler it holds as `self.bars`, accepts
that handler through its own constructor keyword, registers a `build=`
instruction a generic host follows, and spells out its declaration, data entry,
and author body concretely:

```python
# quant/strategies/example_equity/strategy.py
import pandas as pd

from quant.core import Delivered, StrategyBase
from quant.order import Order, make_order
from quant.utils.time import closed_bar_asof

class ExampleEquityStrategy(StrategyBase):
    name = "example_equity"
    venue = "backtest"

    def __init__(self, config=None, *, bars=None):
        super().__init__(config or ExampleEquityConfig())
        # The handler this strategy reads is its OWN attribute: the base has no
        # data slot. A host that builds the strategy may pass it here.
        self.bars = bars
        self._last_delivered: pd.Timestamp | None = None

    async def fetch(self, venue, *, stop=None, run_start=None):
        # Data entry: walk the bar-open stamps the injected handler serves and
        # yield one Delivered window per closed bar (this loop is the schedule).
        # venue is taken for the session gate and fill routing — it serves no
        # data, so every read names its series on self.bars.
        source = self.bars
        if source is None:
            raise RuntimeError(
                f"strategy {self.name!r} reads 1h bars but was constructed "
                "without one; build it with bars=<handler>"
            )
        instrument = self.config.instruments[0]
        # A deliberately wide probe: the handler trims every read to the bars it
        # actually holds, so this grid is exactly the bars this run may decide.
        grid = source.get_data(
            instrument, "bars", "1h",
            pd.Timestamp("2000-01-01"), pd.Timestamp("2030-12-31"),
        )
        if grid is None or grid.empty:
            return
        lookback = pd.Timedelta(days=self.config.BARS_LOOKBACK_DAYS)
        at_least = pd.Timestamp(run_start) if run_start is not None else None
        for ts in grid.sort_index().index:
            if at_least is not None and ts < at_least:
                continue
            # The window ending at the last closed bar for this tick: the same
            # closed-bar trim the backtest replay handler applies per bar.
            window = source.get_data(
                instrument, "bars", "1h",
                closed_bar_asof(ts, "1h") - lookback, closed_bar_asof(ts, "1h"),
            )
            yield Delivered(window, ts, "1h")

    def decide(self, data, portfolio) -> list[Order]:
        bars = data                     # adjusted Close only (invariant)
        fast = bars["Close"].rolling(self.config.fast_window).mean()
        slow = bars["Close"].rolling(self.config.slow_window).mean()
        instrument = self.config.instruments[0]
        out: list[Order] = []

        # Manage pass — the folded manage_trade/evaluate_manage_exit role:
        # exits are opposite-side orders sized from the open position.
        for pos in portfolio.open_positions(self.name):
            if exit_risk_hit(pos, self.config) or _crossed(fast, slow, down=True):
                side = Side.SELL if pos.direction > 0 else Side.BUY
                out.append(make_order(instrument, side, pos.qty,
                                      strategy=self.name, tag="exit"))

        # Signal pass — the folded generate_signals + sizing role.
        if _crossed(fast, slow, down=False) and not portfolio.open_positions(self.name):
            qty = size_equity_lot(portfolio, float(bars["Close"].iloc[-1]),
                                  instrument=instrument,
                                  buying_power_fraction=self.config.buying_power_fraction)
            if qty > 0:
                out.append(make_order(instrument, Side.BUY, qty, strategy=self.name))
        return out
```

#### Scenario: Reference strategy constructs with resolvable declarations
- **GIVEN** the shipped `ExampleEquityStrategy` with its config
- **WHEN** it is constructed
- **THEN** the instruments and venue resolve against `quant.venue`, and
  `fetch`/`decide` are callable

#### Scenario: Backtest entry behavior matches the pre-change reference
- **GIVEN** the same synthetic fixture
- **WHEN** the reference backtests on this surface
- **THEN** the entry decisions match the pre-change reference exactly

#### Scenario: Risk exits still fire on the same conditions
- **GIVEN** an open position whose risk has hit
- **WHEN** `decide` evaluates it
- **THEN** an opposite-side `Order` exit is returned with the same conditions
  as the pre-change reference

### Requirement: Typed author body return

The author body MUST return typed decision items: `decide(data, portfolio)`
returns `list[Order]`. Every `Order` is a typed `quant.order.Order` built
through `make_order` — an exit or reduce is an opposite-side `Order` at the
author-chosen quantity, never a separate exit type. Any other item type
returned by the body MUST be rejected for that frame — logged, never
submitted — and the frame stays deterministic.

#### Scenario: Exit intent carries a typed position
- **GIVEN** an open position in the injected portfolio
- **WHEN** the author body returns an exit for it
- **THEN** the returned order is an opposite-side typed `Order` sized from the
  typed `Position` — no bare dict or `Any`

#### Scenario: Unknown item type is loud and unsent
- **GIVEN** the author body returns an item that is not an `Order`
- **WHEN** the frame is dispatched
- **THEN** the item is logged, is not submitted to the venue, and the frame
  stays deterministic

#### Scenario: Decide return is fully typed
- **GIVEN** the author body evaluates a frame
- **WHEN** it returns decisions
- **THEN** every item is a typed `Order` — no untyped items on the seam

### Requirement: Partial reduce via the portfolio order book

The injected portfolio MUST reconcile fills into positions as an order
book: an opposing fill reduces the open quantity (partial) or closes it
(full), and a same-direction fill adjusts it. The engine MUST NOT translate
or reshape decision items before submission — the venue execution client
applies each returned `Order`'s fill to the portfolio, which does the
reconciliation. This is what makes partial reduce first-class: the author
picks the quantity, the book does the rest.

#### Scenario: Trim a position
GIVEN an open position of 10 units
WHEN the author body returns an opposite-side order for 4 units
THEN the portfolio books a reduce to 6 open units with partial realized PnL on the closed portion

#### Scenario: Close a position
GIVEN an open position of 10 units
WHEN the author body returns an opposite-side order for 10 units
THEN the portfolio books a close to 0 open units with full realized PnL and a trade-log entry

#### Scenario: Overshoot reconciles as a flip
GIVEN an open position of 10 units
WHEN the author body returns an opposite-side order for 15 units
THEN the fill closes the 10 and the residual 5 opens a position on the opposite side (existing fill/submit reconciliation semantics)

### Requirement: The strategy owns the handlers it reads

A strategy that reads data MUST hold the handlers as its own attributes and
read them from `fetch(venue, *, stop=None, run_start=None)` — an async
generator that yields one `Delivered` frame per decision. `StrategyBase` has no
data slot and no `data=` keyword, and the venue serves no data, so every read
names its series on a handler the strategy holds
(`self.bars.get_data(instrument, kind, cadence, start, end)`). Handlers MUST
arrive at construction: a strategy takes them as constructor keywords, and a
strategy that a generic host must build registers a `build=` instruction with
its name — a callable that takes the host's environment object and returns a
constructed instance. A host MUST construct the strategy through that
instruction and MUST NOT attach anything to an instance after construction. A
strategy needing several handlers takes all of them through its constructor,
and its builder reads one named role per handler from the host environment.
`fetch` MUST NOT read a wall clock or poll — producers own timing — and
`decide` MUST NOT read data at all.

#### Scenario: fetch reads the strategy's own handler
- **GIVEN** a strategy constructed with a bar handler
- **WHEN** `fetch` runs
- **THEN** every read names its series on that handler, and no read goes through
  the venue

#### Scenario: A generic host builds through the registry instruction
- **GIVEN** a strategy whose registry entry carries a `build=` callable
- **WHEN** a host composes that strategy
- **THEN** the host calls the builder with its environment, receives a
  constructed instance, and never mutates an instance afterwards

#### Scenario: A strategy with no builder is constructed bare
- **GIVEN** a strategy registered without a `build=` callable
- **WHEN** a host prepares the run
- **THEN** the host constructs it with no arguments and the strategy runs
  unchanged

#### Scenario: Several handlers on one strategy
- **GIVEN** a strategy that reads bars and quotes
- **WHEN** it is constructed with one handler per series
- **THEN** each attribute is read independently in `fetch`, with no shared
  protocol between them

#### Scenario: decide reads nothing
- **GIVEN** a delivered frame and the read-only portfolio
- **WHEN** the author body runs
- **THEN** it performs no data read, no poll and no clock read, and returns
  typed `Order`s only

#### Scenario: Decisions are fetch-driven
- **GIVEN** a strategy whose `fetch` yields one frame per closed bar
- **WHEN** its `run` executes
- **THEN** `decide` is called exactly once per yielded frame and the records
  match the fetched frames in order
