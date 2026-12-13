# Venue — `quant.venue` (spec `venue`)

The venue is the single, swappable unit a strategy trades through: **identity +
session/calendar state + market-data source + execution client** in one object.
A strategy addresses every broker-and-session concern through its venue — it
never scrapes calendars, bars, or order plumbing from scattered modules.
`AlpacaVenue` (live) and `BacktestVenue` (simulation) ship; extra venues
register by name, and swapping one for the other leaves strategy and decision
code unchanged.

## Invariants (do not break without discussion)

1. **One object serves session + broker roles.** Open/close times, historical
   bars (`data_source`), and order submission (`execution_client`) all come
   from the venue object. There is no supported path that reads these from
   elsewhere.
2. **Naive-UTC decision boundary.** Timezone-aware values live *inside* venue
   adapters; everything crossing into the decision path is UTC-naive. The only
   sanctioned conversion is `to_utc_naive`. A value that violates this is a
   bug at the boundary, not policy.
3. **Determinism is sealed in the backtest venue.** `BacktestVenue` answers
   session state from the injected simulation `now` + its configured window —
   never the host wall clock. The same simulated timestamp always yields the
   same open/closed answer, on any machine, at any wall time (guarded by the
   deterministic-backtest tests).
4. **Session fallback is logged, never fatal.** If the calendar is unavailable
   or returns a closure, the venue falls back to documented default hours with
   a log. Live venues treat an unknown day as closed-and-defaults; the backtest
   venue's simulation timeline is open-by-config. The forced-close moment is
   always derived once — whatever close is in effect (calendar or default)
   minus `force_close_before_minutes` — so the calendar-less fallback carries
   the same exit buffer as the calendar branch, never zero.
5. **The venue is the final order-execution authority.** The strategy's own
   `run` submits every typed `Order` the author body builds via
   `make_order(instrument, …)` (`quant.order`;
   `ExecutionClientProtocol.submit(order, now=..., cadence=...)`) to the venue's
   execution client and reports a `Fill`; a reported fill feeds the shared
   `Portfolio` the strategy reads. The strategy never holds a broker object —
   only the venue declaration and its typed seams.
6. **Rollover recomputes.** Session state re-resolves per date; a query after
   date rollover refreshes open/close/forced-close from the calendar rather
   than reusing a cached previous-day window.

## The venue surface (`quant.venue.base`)

The `Venue` Protocol composes four concerns:

- **`.data_source`** — a `DataSourceProtocol | None`. Bars come from
  `data_source.get_data(feed, start, end, ...)`, the feed-keyed seam (a typed
  `Feed` request returning the canonical `BARS_COLUMNS` shape; see
  `agents/data-access.md`).
- **`.execution_client`** — an `ExecutionClientProtocol | None`. Orders go
  through `execution_client.submit(order, now=..., cadence=...) -> Fill | None`
  (the strategy's `run` forwards the delivery clock + feed cadence so the venue
  can price/route the fill); a `None` return means the order was not filled on
  this attempt (gated/rejected).
- **Session/calendar** — `session_for(now) -> SessionDay`,
  `is_open_at(now)`, and `allows_entry_at(now)` drive scheduling. `SessionDay`
  is the frozen `(on, open, close, forced_close)` UTC-naive window for one
  trading day with `is_open(now)` / `allows_entry(now)`. Calls go through
  `BaseVenue`, which recomputes on date rollover and falls back to documented
  default hours with a log when the calendar is unavailable.
- **`.id`** — a stable string identifying the venue (registry key).

Hosts may leave `data_source` / `execution_client` unset at construction and
attach them later (the backtester wires its windowed handler and fill engine in
its simulation loop; the live trader wires the broker source and execution
client). `BaseVenue` provides the shared session/calendar resolution; concrete
venues subclass it. The strategy's own `run` (see `agents/decision-engine.md`)
is the one pipeline that consumes all four surfaces.

## Where it lives

| Path | Responsibility |
|---|---|
| `quant/src/quant/venue/base.py` | `Venue` / `CalendarProtocol` / `DataSourceProtocol` / `ExecutionClientProtocol` protocols, `BaseVenue` (session resolution), `to_utc_naive`, `SessionDay` |
| `quant/src/quant/venue/backtest.py` | `BacktestVenue` — deterministic simulation-timeline venue; `BacktestExecutionClient` — the backtest fill engine (typed-`Order` seam + run ledger + end-of-run forced-close) |
| `quant/src/quant/venue/alpaca.py` | `AlpacaCalendar` + `AlpacaVenue` — live NY→UTC calendar + injectable data/execution |
| `quant/src/quant/venue/live.py` | `LiveExecutionClient` — live gated submission + partial-fill reconciliation feeding the shared `Portfolio` |
| `quant/src/quant/venue/_registry.py` | `register_venue` / `venue_by_name` (built-ins `alpaca`, `backtest`) |

## Quickstart — the venue primitive offline

```python
from datetime import datetime

import pandas as pd

from quant.data import Feed, SyntheticDataHandler
from quant.venue import BacktestVenue, to_utc_naive, venue_by_name
from quant.venue.base import DataSourceProtocol

# Deterministic backtest venue: answers session state from the simulated
# timestamp, never the wall clock. Defaults: 13:30–20:00 UTC equity window.
venue = BacktestVenue()
print(venue.id)                       # "backtest"

print(venue.is_open_at(datetime(2024, 6, 3, 15, 0)))   # True   (in window)
print(venue.is_open_at(datetime(2024, 6, 3, 9, 0)))    # False  (pre-open)

# Canonical boundary: tz-naive UTC everywhere decisions run.
print(to_utc_naive(pd.Timestamp("2024-06-03 15:00", tz="UTC")))
# 2024-06-03 15:00:00


# The data source is a `DataSourceProtocol` duck-type attached to the venue,
# fulfilling typed feeds via get_data(feed, start, end).
feed = Feed(symbol="SPY", venue="backtest", cadence="1d")

source = SyntheticDataHandler()                   # offline, keyless bars
assert isinstance(source, DataSourceProtocol)     # runtime-checkable

venue = BacktestVenue(data_source=source)
df = venue.data_source.get_data(feed, "2024-01-02", "2024-03-29")
print(df.columns.tolist())                        # Open/High/Low/Close/Volume

# Venues also resolve by name from config.
print(venue_by_name("backtest").id)               # "backtest"
```

The same strategy code runs identically against `AlpacaVenue` (live) — only the
venue object differs; decisions and session semantics are unchanged.

## Extension points

- **New venue** (a broker, a paper simulator, a backfilled historical venue):
  implement the `Venue` protocol (or subclass `BaseVenue`) and register it —
  `register_venue("my_broker", MyVenue)` — so it becomes resolvable by name as
  a sibling of `alpaca` / `backtest`.
- **Real calendar** — implement `CalendarProtocol.open_close_for(on)` returning
  `(open_utc_naive, close_utc_naive)` (or `None` for a closure) and inject it.
  `AlpacaCalendar` is the shipped live reference.
- **Data source** — attach any `DataSourceProtocol`
  (`get_data(feed, start, end)`); the strategy-run path stays deterministic as
  long as bars are adjusted.
- **Execution client** — inject an execution client with your broker's fill
  semantics; the strategy's `run` submits through it, so only the venue's
  execution surface changes.

## Verify

The quickstart above was validated by executing its code paths (`uv run python -
<<'PY' ... PY`): venue identity, `is_open_at` on/off window, `to_utc_naive`, the
`DataSourceProtocol` runtime check, the `venue.data_source.get_data(sub, ...)`
read, and `venue_by_name("backtest")` all returned the expected outputs.