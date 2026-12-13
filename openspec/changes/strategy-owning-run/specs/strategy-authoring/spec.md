# Spec Delta

## MODIFIED Requirements

### Requirement: Declarative strategy surface

A strategy MUST be one class — `StrategyBase` (`quant.core`,
strategy-primitive decision) — providing `fetch(now, venue)`, a single
author body `decide(data, portfolio) -> list[Order]`, and an inherited
`run(venue, source)`. `fetch` MUST be the data entry: it publishes exactly
the data frames the strategy's decision needs at the strategy's OWN cadence
into a per-strategy asyncio pub/sub queue (live: the method owns its
cadence, e.g. 15m bars or any data; backtest: the deterministic replay feeds
the identical settled sequence through the same seam). `decide` MUST be the
one decision function over the published frames + the injected read-only
Portfolio: it generates entries AND evaluates the portfolio's open positions
for exits — an exit is an opposite-side `Order` sized by the author from the
open position, never a separate `ExitIntent` type. `run` MUST own the whole
pipeline: subscribe/feed the queue, gate on the venue session, `fetch`→
`decide`, and route returned `Order`s to the venue's execution client. A
strategy MUST construct with resolvable declarations and callable `fetch`
and `decide`; the 3-method contract
(`calculate_indicators`/`generate_signals`/`manage_trade`) and its signal
strings MUST NOT appear on this surface.

#### Scenario: Bar-driven strategy constructs and resolves
GIVEN a strategy declaring instruments, a feed/cadence, and a venue
WHEN it is constructed
THEN the declarations resolve against the data port and `quant/venue`, and `fetch` + `decide` are callable

#### Scenario: Decision body runs over typed data
GIVEN typed data frames published by the strategy's `fetch`
WHEN `decide` evaluates
THEN it reads typed bars (adjusted only) plus the injected `portfolio`, and returns typed `Order`s — no exit-intent type, no signal-string protocol

#### Scenario: Decide evaluates existing positions for exits
GIVEN the injected `portfolio` holding open positions for this strategy
WHEN `decide` runs
THEN it evaluates those positions (entry price, qty, exposure, holding time) over manage-cadence data and may return opposite-side `Order`s sized at any fraction of the open quantity — the `manage_trade`/`evaluate_manage_exit` role folded into `decide`

#### Scenario: Exit intent closes a position on manage-cadence data
GIVEN an open position and its manage-cadence frames
WHEN the author body returns an opposite-side `Order` to close or reduce it
THEN `run` routes the order to the venue — no engine-side manage machinery and no exit-intent type is invoked

#### Scenario: Exit intent is gone from the surface
GIVEN a strategy body written for a previous `ExitIntent` contract
WHEN its `decide` is inspected
THEN `ExitIntent` is absent from the strategy base — exits and reduces are `Order`s only

### Requirement: Venue is the order seam

The strategy MUST build typed `Order`s through
`quant.order.make_order(instrument, side, qty, ...)` and return them from
`decide`; `StrategyBase.run` MUST submit them to the strategy's declared
venue's execution client (the venue is the final order-execution authority).
Fill reporting from the venue MUST feed the Portfolio the strategy reads, and
the strategy MUST NOT talk to a broker client directly.

#### Scenario: Order built on the instrument and submitted to the venue
GIVEN the author body decides to act
WHEN `decide` returns and `run` drives the submission
THEN the order is built via `quant.order.make_order(instrument, ...)` and submitted to the declared venue's execution client

#### Scenario: Fill reporting feeds the portfolio
GIVEN a venue fill for a submitted order
WHEN the fill is reported
THEN the Portfolio the strategy reads reflects the fill (open exposure grows; filled quantity updates the position schema)

#### Scenario: No broker client in the strategy
GIVEN an author body
WHEN it inspects its imports and attributes
THEN it holds only the venue id/declaration and typed seams — no broker SDK object is reachable

### Requirement: Reference strategy — canonical worked example

The change MUST ship a rewritten `example_equity` as the single canonical
worked example of the `StrategyBase` surface (the reference the SDK, docs,
and golden/parity tests use), preserving its pre-change entry behavior so it
can be validated exactly. Its declaration and author body MUST be spelled
out concretely:

```python
# quant/strategies/example_equity/strategy.py (StrategyBase rewrite)
from quant.core import StrategyBase
from quant.data import Feed
from quant.order import make_order

class ExampleEquityStrategy(StrategyBase):
    name = "example_equity"
    config = ExampleEquityConfig(
        instruments=[EquityInstrument(
            symbol="SPY", venue="backtest",
            price_precision=2, lot_size=1,
        )],
        venue="backtest",
        feeds=[Feed(symbol="SPY", venue="backtest", cadence="15m")],  # for fetch
        # framework risk/execution fields kept for the author to read:
        initial_capital=100_000.0, buying_power_fraction=0.95,
        max_concurrent_positions=1, pre_load_days=60, data_delay=0,
        stop_loss_percent=0.05, take_profit_percent=-1.0,
        max_holding_minutes=60*24*30,
        fast_window=10, slow_window=30,   # MA cross windows (legacy 10/30)
    )

    def fetch(self, now, venue):
        # publish closed frames at the 15m cadence against the strategy's
        # own cursor; empty stream = not due. ``closed_bar_asof(now, "15m")``
        bars = venue.data_source.get_data(feed, window_start, now)
        yield bars   # one published frame per due cadence step

    def decide(self, data, portfolio) -> list[Order]:
        bars = data                       # adjusted bars only (invariant)
        fast = bars.close.rolling(self.config.fast_window).mean()
        slow = bars.close.rolling(self.config.slow_window).mean()
        out: list[Order] = []

        # Manage pass — the folded manage_trade/evaluate_manage_exit role.
        for pos in portfolio.open_positions(self.name):
            if exit_risk_hit(pos, self.config) or cross_down(fast, slow):
                out.append(make_order(self.config.instruments[0], "SELL", pos.quantity))

        # Signal pass — the folded generate_signals + sizing role.
        if cross_up(fast, slow) and len(portfolio.open_positions(self.name)) < \
                self.config.max_concurrent_positions:
            qty = size_equity_lot(
                portfolio,                    # read-only equity / buying power
                bars.close.iloc[-1],
                instrument=self.config.instruments[0],
            )
            out.append(make_order(self.config.instruments[0], "BUY", qty))
        return out
```

The rewrite MUST keep the pre-change MA windows (10/30) and the ~0.95
buying-power-fraction entry sizing semantics so the golden comparison over
the same synthetic fixture produces the **same entry decision sequence** as
the prior `ExampleEquityStrategy` — now delivered through `fetch` →
`decide` under `run`, sized on the instrument (lot/price precision) against
the injected read-only `portfolio`, with stops/max-hold evaluated by the
author body, never via `CAPITAL_PER_TRADE`/`SIZING_STRATEGIES`.

#### Scenario: Reference strategy constructs with resolvable declarations
GIVEN the rewritten `example_equity` declaration above
WHEN it is constructed on the backtest root and the live root
THEN `config.instruments`, the feed/cadence declaration, and `config.venue` resolve on both roots and `fetch` + `decide` are callable

#### Scenario: Backtest entry behavior matches the pre-change reference
GIVEN the same synthetic fixture as the prior golden
WHEN the rewritten strategy runs in backtest through `StrategyBase.run`
THEN the entry decision sequence matches the pre-change `example_equity` (golden comparison), with sizing expressed on the instrument + portfolio and risk exits evaluated by the author body

#### Scenario: Risk exits still fire on the same conditions
GIVEN the legacy strategy's stop-loss / max-hold conditions
WHEN the author body's manage pass runs on the same positions
THEN the same exits are produced that the engine's manage machinery used to produce for `example_equity`

### Requirement: Typed author body return

The author body MUST return typed decision items only: `decide(data,
portfolio)` returns `list[Order]` — typed `quant.order.Order` built through
`make_order`. No other item type (exit intents, dicts, `Any`) MAY be
returned; any other item type MUST be rejected loudly for that tick —
logged and surfaced through telemetry — and MUST NOT be submitted.

#### Scenario: Exit intent carries a typed position
GIVEN an open position in the injected portfolio
WHEN the author body evaluates exits
THEN any exit decision is expressed as an opposite-side typed `Order` sized from the typed Position object, never a bare dict or `Any`

#### Scenario: Unknown item type is loud and unsent
GIVEN the author body returns an item that is not a typed `Order`
WHEN the tick is processed
THEN the item is logged and surfaced through telemetry, is not submitted to the venue, and the tick stays deterministic

#### Scenario: Decide return is fully typed
GIVEN the author body evaluates a tick
WHEN it returns decisions
THEN every item is a typed `Order` — no untyped items on the seam

## REMOVED Requirements

### Requirement: Strategy declares node overrides

**Reason**: The node pipeline the override declarations targeted
(`DetermineDue` scheduling rule and data adapters at the ServeData→ShapeEvents
seam) is deleted with the engine. `node_bodies` and `data_adapters` config
fields no longer exist.

**Migration**: Custom scheduling now lives inside the strategy's `fetch`
cadence cursor (`closed_bar_asof(now, cadence)` against the strategy's own
cursor); non-subscription-shaped data (sentiment, economic calendars, account
snapshots) enters through `fetch` yields as plain frames and reaches `decide`
directly.
