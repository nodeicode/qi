# Data access — `quant.data` + `DataSourceProtocol` (spec `data-access`)

Data is the primitive every strategy touches regardless of venue or asset. The
SDK exposes **one** protocol — `DataSourceProtocol.get_data(subscription,
start, end, ...) -> DataFrame` — fulfilled by the live handler (REST +
persistent cache + in-memory fast path), the backtest handler (windowed views
of pre-loaded frames), and the offline synthetic handler (generated bars), so
decisions read **identical-shaped bars** in research, backtest, and live.
`DataSourceProtocol` lives in `quant.venue.base` (the venue owns its data
source); it is re-exported as `DataHandlerProtocol` in `quant.core.protocols`.
Any handler that implements it drops into a venue and an engine unchanged.

A request is a typed `Subscription(instrument, datatype, cadence)` (defined in
`quant.data.subscription` alongside `Datatype`, `BARS_COLUMNS`, and
`normalize_bars_frame`), not a bare ticker — so the handler returns bars for a
specific instrument at a specific cadence with the canonical OHLCV shape.
The ticker-based REST method `get_historical_data` (argued by ``ticker``,
``start``, ``end``, ``interval``) lives **only** on `AlpacaDataHandler` as its
own broker method (and its subscription form `get_data` routes into it); it is
never the protocol/engine seam.

## Invariants (do not break without discussion)

1. **One shape for live, backtest, and offline.** Same `Subscription` and
   `[start, end]` range → every handler returns frames carrying the same column
   names (`BARS_COLUMNS`, enforced by `normalize_bars_frame`: required columns
   first in canonical order, any extra column the feed publishes kept after
   them) and the same timestamp normalization (tz-naive UTC). A handler for an
   instrument with no corporate-action adjustments accepts and ignores the
   `adjustment` argument.
2. **Adjusted bars are the decision surface.** Signals run on adjusted bars
   only; `Raw_Close` is backtest-only execution, never readable on the live
   decision path.
3. **Only fully-settled bars are served.** The live in-memory store appends a
   bucket only when all its minutes have arrived — a partially formed bar is
   never visible to a read. Reads never get a bar newer than the live stream
   has closed; the backtest handler likewise trims still-forming bars at
   `end`.
4. **Answers come from memory when covered, else cache/REST with a log.** A
   request covered by a seeded buffer or the in-memory store is answered
   without disk or network; a miss falls back to cache/REST and logs the miss.
5. **Persistent cache is byte-stable.** Fetched history is cached to disk per
   (ticker/interval/adjustment); `use_cache=True` serves cached windows without
   re-fetching and the cached frame equals the one a fetch would return.
6. **Cache root is machine-level, never repo-local.** The cache lives at one
   user-writable root shared by all checkouts: `QI_CACHE_DIR` if set, else
   `~/.qi/cache` (POSIX) or `%LOCALAPPDATA%/qi/cache` (Windows). The default is
   never inside the repository, so worktrees and clones share one populated
   cache; an explicit `cache_dir` overrides resolution per handler.

## Where it lives

| Path | Responsibility |
|---|---|
| `quant/src/quant/venue/base.py` | `DataSourceProtocol` — the data primitive's contract (`get_data(...)`) |
| `quant/src/quant/core/protocols.py` | `DataHandlerProtocol` — re-export of `DataSourceProtocol` |
| `quant/src/quant/data/subscription.py` | `Subscription` / `Datatype` / `BARS_COLUMNS` / `normalize_bars_frame` |
| `quant/src/quant/data/quotes.py` | point-in-time quotes: `QUOTE_COLUMNS`, `newest_quote` (at-or-before, no lookahead), `resolve_quotes` (all-or-nothing) |
| `quant/src/quant/data/data_handler.py` | `AlpacaDataHandler` — live handler: REST (`get_historical_data`) + persistent cache + MemBars fast path |
| `quant/src/quant/backtest/backtest_data_handler.py` | `BacktestDataHandler` — windowed views of pre-loaded frames |
| `quant/src/quant/data/synthetic_data_handler.py` | `SyntheticDataHandler` — deterministic offline bars (no network/keys) |
| `quant/src/quant/data/_times.py` | canonical tz-naive UTC timestamp normalization |

## Quickstart — the data primitive offline

```python
import pandas as pd

from quant.data import Datatype, Subscription, SyntheticDataHandler
from quant.instruments import EquityInstrument
from quant.venue import BacktestVenue
from quant.venue.base import DataSourceProtocol

# A typed subscription the handlers all fulfill: (instrument, datatype, cadence).
instrument = EquityInstrument(symbol="SPY", venue="backtest",
                              price_precision=2, lot_size=1)
sub = Subscription(instrument=instrument, datatype=Datatype.BARS, cadence="1d")

# Any object implementing the protocol is a data source. SyntheticDataHandler is
# the offline, keyless example (deterministic generated bars).
source = SyntheticDataHandler()
assert isinstance(source, DataSourceProtocol)   # runtime-checkable

# A venue owns its data source; the engine reads bars through the same object.
venue = BacktestVenue(data_source=source)
df = venue.data_source.get_data(sub, "2024-01-02", "2024-03-29")
print(df.columns.tolist())          # Open/High/Low/Close/Volume
print(df.Close.iloc[-1])            # last synthetic close
```

The same `get_data(subscription, start, end)` call works against
`AlpacaDataHandler` (live — routes into its REST `get_historical_data` plus
cache/MemBars) and `BacktestDataHandler` (backtest — `searchsorted` windows over
pre-loaded frames). `adjustment` is tolerated even for instruments with no
corporate actions, and the tz-naive-UTC index matches all roots for the same
subscription/range.

## Point-in-time quotes (`quant.data.quotes`)

Bars are read as windows; a quote is read as one instant ("the newest two-sided
row at or before this fill clock"). That second question has its own one-method
seam, `QuoteSource.resolve(instrument, asof) -> DataFrame` in canonical
`QUOTE_COLUMNS` shape, and its own selection rule, `newest_quote` (skip
non-positive rows, never read a future row, optional age bound, no model-price
fallback). `resolve_quotes` prices a set of instruments all-or-nothing, so an
unpriceable leg aborts the fill instead of inventing a number.

A provider is **not** one datatype: the same object may answer both seams when
it actually has both kinds of data (a live broker serving equity bars plus live
quotes; a historical store serving quotes only). Nothing in `quant.data.quotes`
knows which vendor answered, so a fixture or a test double satisfies it just as
well, and adding a provider never touches the fill path.

## Extension points

- **New data source** (a provider, a local parquet store, an event replay):
  implement `DataSourceProtocol` (`get_data(subscription, start, end)`) and
  drop it into a venue / engine. The engine stays deterministic as long as
  bars are adjusted + bar-driven.
- **A provider with quotes**: add `resolve(instrument, asof)` to the same object
  and thread it where the fill path asks for quotes; the row shape and the
  at-or-before rule are already fixed by `quant.data.quotes`.
- **Another live fast path / admission policy** — build on the cache + in-memory
  store behind the protocol; only the handler changes.
- **Registration/discovery** — as the sibling of the strategy registry, data
  sources resolve by name; a `quant.datasources` entry-point group lets an
  external distribution register one with no SDK change.

## Verify

The quickstart above was validated by executing its code paths (`uv run python -
<<'PY' ... PY`): the `DataSourceProtocol` runtime check, the venue-owned
`data_source.get_data(sub, ...)` call, and the column / shape assertions
matched.