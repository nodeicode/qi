# Spec Delta

## MODIFIED Requirements

### Requirement: Reference strategy — canonical worked example

The change MUST rewrite `example_equity` as the single canonical worked
example of the strategy-driven surface (the reference the SDK, docs, and
golden/parity tests use), preserving its pre-change entry behavior so it can
be validated exactly. Its declaration, data entry, and author body MUST be
spelled out concretely:

```python
# quant/strategies/example_equity/strategy.py (strategy-driven rewrite)
import pandas as pd

from quant.core import Delivered, StrategyBase
from quant.data import Subscription, Datatype
from quant.order import make_order

class ExampleEquityStrategy(StrategyBase):
    name = "example_equity"

    def __init__(self, config):
        self.config = config
        super().__init__()
        self.subscriptions = [
            Subscription(self.config.instruments[0], Datatype.BARS, "1h"),
        ]

    async def fetch(self, venue, *, stop=None, run_start=None):
        # Data entry: walk the venue-served bar index and yield one
        # Delivered window per closed bar (the schedule is this loop).
        sub = self.subscriptions[0]
        grid = venue.get_data(sub, "2000-01-01", "2030-12-31")
        if grid is None or grid.empty:
            return
        at_least = pd.Timestamp(run_start) if run_start is not None else grid.index.min()
        for ts in grid.sort_index().index:
            if ts < at_least:
                continue
            window = venue.get_data(sub, ts - pd.Timedelta(days=120), ts)
            yield Delivered(window, ts, "1h")

    def decide(self, data, portfolio) -> list:
        bars = data                     # adjusted Close only (invariant)
        fast = bars["Close"].rolling(self.config.fast_window).mean()
        slow = bars["Close"].rolling(self.config.slow_window).mean()
        instrument = self.config.instruments[0]
        out: list = []

        # Manage pass — the folded manage_trade/evaluate_manage_exit role:
        # exits are opposite-side orders sized from the open position.
        for pos in portfolio.open_positions(self.name):
            if exit_risk_hit(pos, self.config) or crossed(fast, slow, down=True):
                side = Side.SELL if pos.direction > 0 else Side.BUY
                out.append(make_order(instrument, side, pos.qty,
                                      strategy=self.name, tag="exit"))

        # Signal pass — the folded generate_signals + sizing role.
        if crossed(fast, slow, down=False) and not portfolio.open_positions(self.name):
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
