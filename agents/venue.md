# Venue — `quant.venue` (spec `venue`)

The venue is the single, swappable unit a strategy trades through: **identity +
session/calendar state + account access + execution client** in one object, and
nothing else. A strategy/engine addresses every broker-and-session concern
through its venue — it never scrapes calendars, accounts, or order plumbing
from scattered modules. `AlpacaVenue` (live) and `BacktestVenue` (simulation)
ship; extra venues register by name, and swapping one for the other leaves
strategy and decision code unchanged.

A venue **never holds or serves market data**. Data lives in the data leaf
(`quant.data`): each strategy owns the concrete handler its host injected and
calls it from `fetch` (see `agents/data-access.md`).

## Invariants (do not break without discussion)

1. **One object serves session, account, and broker roles.** Open/close times,
   the account view, and order submission (`execution_client`) all come from
   the venue object. There is no supported path that reads these from
   elsewhere — and no data surface on it at all.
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
5. **The order seam is typed orders in, fills out.** `execution_client`
   accepts the typed `Order` the author body builds via
   `make_order(instrument, …)` (`quant.order`;
   `ExecutionClientProtocol.submit(order)`), with the decision instant and bar
   cadence forwarded so the venue owns the fill clock and the fill price, and
   reports a `Fill`; a reported fill feeds the shared `Portfolio` the strategy
   reads. The strategy never holds a broker object — only the venue declaration
   and its typed seams.
6. **Bars are for analysis; execution prices itself.** A fill is priced from
   the market price at the fill instant — the backtest client's host-injected
   `price_at` tape, or live's broker fill — and a bar price is only a logged
   approximation (never a data-layer surface the venue reads as a quote).
7. **The account is derived from the venue, never injected into the pipeline.**
   `reconstruct_portfolio(now)` re-materialises the venue's account as a Qi
   `Portfolio` (live: the broker account; backtest: the simulation ledger).
   `StrategyBase._portfolio_view` reads it every frame, so a venue fill appears
   on the next frame's view.
8. **Rollover recomputes.** Session state re-resolves per date; a query after
   date rollover refreshes open/close/forced-close from the calendar rather
   than reusing a cached previous-day window.

## The venue surface (`quant.venue.base`)

The `Venue` Protocol composes three concerns plus identity:

- **`.id`** — a stable string identifying the venue (registry key).
- **Session/calendar** — `session_for(now) -> SessionDay`, `is_open_at(now)`,
  and `allows_entry_at(now)` drive scheduling. `SessionDay` is the frozen
  `(on, open, close, forced_close)` UTC-naive window for one trading day with
  `is_open(now)` / `allows_entry(now)`. Calls go through `BaseVenue`, which
  recomputes on date rollover and falls back to documented default hours with
  a log when the calendar is unavailable.
- **Account access** — `.portfolio` plus `reconstruct_portfolio(now)`, the
  derived `Portfolio` the engine injects into the author body.
- **`.execution_client`** — an `ExecutionClientProtocol | None`. Orders go
  through `execution_client.submit(order, now=…, cadence=…) -> Fill | None`; a
  `None` return means the order was not filled on this attempt
  (gated/rejected). The client also carries the broker `clients` ledger on a
  live venue, so broker auth lives with the venue, not with a data handler.

A host may leave `execution_client` / `portfolio` unset at construction and
attach them later (the backtester wires its fill engine and simulation ledger
in its run; the live trader wires the execution client and reads the broker
account). `BaseVenue` provides the shared session/calendar resolution; concrete
venues subclass it.

## Where it lives

| Path | Responsibility |
|---|---|
| `quant/src/quant/venue/base.py` | `Venue` / `CalendarProtocol` / `ExecutionClientProtocol` protocols, `BaseVenue` (session resolution + account access), `to_utc_naive`, `SessionDay` |
| `quant/src/quant/venue/backtest.py` | `BacktestVenue` — deterministic simulation-timeline venue; `BacktestExecutionClient` — the backtest fill engine (typed-`Order` seam + run ledger + end-of-run forced-close) |
| `quant/src/quant/venue/alpaca.py` | `AlpacaCalendar` + `AlpacaVenue` — live NY→UTC calendar, broker account access, injectable execution |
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

# Forced close is derived from the close in effect, minus a 15-minute buffer.
session = venue.session_for(datetime(2024, 6, 3, 15, 0))
print(session.open, session.close, session.forced_close)

# Canonical boundary: tz-naive UTC everywhere decisions run.
print(to_utc_naive(pd.Timestamp("2024-06-03 15:00", tz="UTC")))
# 2024-06-03 15:00:00

# Venues also resolve by name from config.
print(venue_by_name("backtest").id)   # "backtest"
```

Data is not part of this object: a strategy reads the handler its host
injected (`agents/data-access.md`), so the same strategy code runs against
`AlpacaVenue` (live) and `BacktestVenue` (simulation) with only the venue object
and the injected handler differing.

## Extension points

- **New venue** (a broker, a paper simulator, a backfilled historical venue):
  implement the `Venue` protocol (or subclass `BaseVenue`) and register it —
  `register_venue("my_broker", MyVenue)` — so it becomes resolvable by name as
  a sibling of `alpaca` / `backtest`.
- **Real calendar** — implement `CalendarProtocol.open_close_for(on)` returning
  `(open_utc_naive, close_utc_naive)` (or `None` for a closure) and inject it.
  `AlpacaCalendar` is the shipped live reference.
- **Account reader / fill pricing** — override `reconstruct_portfolio` and
  inject an execution client with your broker's fill semantics; the broker
  remains the source of truth.
