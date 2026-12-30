# Venue — `quant.venue` (spec `venue`)

The venue is the single, swappable unit a strategy trades through: **identity +
session/calendar state + account access + execution client** in one object. A
strategy/engine addresses every broker-and-session concern through its venue —
it never scrapes calendars or order plumbing from scattered modules.
`AlpacaVenue` (live) and `BacktestVenue` (simulation) ship; extra venues
register by name, and swapping one for the other leaves strategy and decision
code unchanged.

A venue serves **no market data**: there is no data-source attribute, no data
read method and no data-source registry on it. A strategy that reads a series
owns the handler and reads it from its own `fetch` (see
`agents/data-access.md`); a host injects that handler into the strategy at
construction.

## Invariants (do not break without discussion)

1. **One object serves session + broker roles.** Open/close times, the account
   the author body sees (`reconstruct_portfolio` / `portfolio`), and order
   submission (`execution_client`) all come from the venue object. There is no
   supported path that reads these from elsewhere.
2. **No data surface.** A venue never holds, attaches or dispatches to a
   market-data handler. Backtest and live differ in the venue's execution client
   and in the handlers a host injects into the strategy — nothing else.
3. **Naive-UTC decision boundary.** Timezone-aware values live *inside* venue
   adapters; everything crossing into the decision path is UTC-naive. The only
   sanctioned conversion is `to_utc_naive`. A value that violates this is a bug
   at the boundary, not policy.
4. **Determinism is sealed in the backtest venue.** `BacktestVenue` answers
   session state from the injected simulation `now` + its configured window —
   never the host wall clock. The same simulated timestamp always yields the
   same open/closed answer, on any machine, at any wall time (guarded by the
   deterministic-backtest tests).
5. **Session fallback is logged, never fatal.** If the calendar is unavailable
   or returns a closure, the venue falls back to documented default hours with
   a log. Live venues treat an unknown day as closed-and-defaults; the backtest
   venue's simulation timeline is open-by-config. The forced-close moment is
   always derived once — whatever close is in effect (calendar or default)
   minus `force_close_before_minutes` — so the calendar-less fallback carries
   the same exit buffer as the calendar branch, never zero.
6. **The order seam is typed orders in, fills out.** `execution_client` accepts
   the typed `Order` the author body builds via `make_order(instrument, …)`
   (`quant.order`; `ExecutionClientProtocol.submit(order, *, now=None,
   cadence=None)`) and reports a `Fill`; a reported fill feeds the shared
   `Portfolio` the strategy reads. The strategy never holds a broker object —
   only the venue declaration and its typed seams.
7. **Rollover recomputes.** Session state re-resolves per date; a query after
   date rollover refreshes open/close/forced-close from the calendar rather
   than reusing a cached previous-day window.
8. **A live venue never authenticates.** `AlpacaVenue` requires the broker
   `clients` ledger as a constructor argument (a mapping of account name to
   broker trading client) and raises `ValueError` when it is `None`. The host
   reads credentials and builds the clients; the venue, its account access and
   its execution client all trade through that ledger.

## The venue surface (`quant.venue.base`)

The `Venue` Protocol composes four concerns:

- **`.id`** — a stable string identifying the venue (registry key).
- **`.execution_client`** — an `ExecutionClientProtocol | None`. Orders go
  through `execution_client.submit(order, now=…, cadence=…) -> Fill | None`; a
  `None` return means the order was not filled on this attempt
  (gated/rejected).
- **Session/calendar** — `session_for(now) -> SessionDay`,
  `is_open_at(now)`, and `allows_entry_at(now)` drive scheduling. `SessionDay`
  is the frozen `(on, open, close, forced_close)` UTC-naive window for one
  trading day with `is_open(now)` / `allows_entry(now)`. Calls go through
  `BaseVenue`, which recomputes on date rollover and falls back to documented
  default hours with a log when the calendar is unavailable.
- **Account access** — `reconstruct_portfolio(now) -> Portfolio | None`: a live
  venue derives it from the broker account, the backtest venue surfaces its
  simulation ledger, and the base returns whatever `portfolio` is attached.
  `StrategyBase._portfolio_view` reads it every frame, so the venue stays the
  single account boundary.

Hosts attach the seams the venue does not build for them: the backtester wires
its fill engine as `execution_client`; a live venue builds its execution client
and account access in `__init__` from the injected ledger. `BaseVenue` provides
the shared session/calendar resolution; concrete venues subclass it. A calendar
or account object is injectable on both, so a venue is testable without keys.

## Where it lives

| Path | Responsibility |
|---|---|
| `quant/src/quant/venue/base.py` | `Venue` / `CalendarProtocol` / `ExecutionClientProtocol` protocols, `BaseVenue` (session resolution + account access), `to_utc_naive`, `SessionDay` |
| `quant/src/quant/venue/backtest.py` | `BacktestVenue` — deterministic simulation-timeline venue; `BacktestExecutionClient` — the backtest fill engine (typed-`Order` seam + run ledger + end-of-run forced-close) |
| `quant/src/quant/venue/alpaca.py` | `AlpacaCalendar` + `AlpacaVenue` — live NY→UTC calendar, injected broker clients ledger, account reconstruction, injectable execution |
| `quant/src/quant/venue/live.py` | `LiveExecutionClient` — live gated submission + partial-fill reconciliation feeding the shared `Portfolio` |
| `quant/src/quant/venue/_registry.py` | `register_venue` / `venue_by_name` (built-ins `alpaca`, `backtest`) |

## Quickstart — the venue primitive offline

```python
from datetime import datetime

import pandas as pd

from quant.venue import BacktestVenue, to_utc_naive, venue_by_name

# Deterministic backtest venue: answers session state from the simulated
# timestamp, never the wall clock. Defaults: 13:30–20:00 UTC equity window.
venue = BacktestVenue()
print(venue.id)                       # "backtest"

print(venue.is_open_at(datetime(2024, 6, 3, 15, 0)))   # True   (in window)
print(venue.is_open_at(datetime(2024, 6, 3, 9, 0)))    # False  (pre-open)

# Canonical boundary: tz-naive UTC everywhere decisions run.
print(to_utc_naive(pd.Timestamp("2024-06-03 15:00", tz="UTC")))
# 2024-06-03 15:00:00

# The venue carries no market data: it has no data read, and a strategy
# reads bars from the handler the host injected into it.
print(hasattr(venue, "get_data"))      # False

# Venues also resolve by name from the registry.
print(venue_by_name("backtest").id)    # "backtest"
```

The same strategy code runs identically against `AlpacaVenue` (live) — the
venue object differs in its session calendar and execution client, and the host
injects a broker-backed handler instead of a replay handler. A live venue is
constructed with the clients its host built:
`AlpacaVenue(clients={"paper": TradingClient(...)}, strategies=[strategy])` —
it reads no credentials itself.

## Extension points

- **New venue** (a broker, a paper simulator, a backfilled historical venue):
  implement the `Venue` protocol (or subclass `BaseVenue`) and register it —
  `register_venue("my_broker", MyVenue)` — so it becomes resolvable by name as
  a sibling of `alpaca` / `backtest`.
- **Real calendar** — implement `CalendarProtocol.open_close_for(on)` returning
  `(open_utc_naive, close_utc_naive)` (or `None` for a closure) and inject it.
  `AlpacaCalendar` is the shipped live reference.
- **Account access** — override `reconstruct_portfolio(now)` to derive a `Qi`
  `Portfolio` from your broker's account state; the pipeline reads it every
  frame, so nothing else has to change.
- **Execution client** — inject an execution client with your broker's fill
  semantics; only the venue's execution surface changes.
- **Data** — not a venue concern: give the strategy a handler of its own (see
  `agents/data-access.md`), and remember a live venue takes its broker clients
  from the host rather than reading them.
