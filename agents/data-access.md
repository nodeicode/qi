# Data access — `quant.data` + `DataSourceProtocol` (spec `data-access`)

Data is the primitive every strategy touches regardless of venue or asset. The
SDK exposes **one** protocol — `DataSourceProtocol.get_data(feed, start, end,
...) -> DataFrame` — fulfilled by the live handler (streams + REST +
persistent cache + in-memory fast path), the backtest handler (windowed views
of pre-loaded frames), and the offline synthetic handler (generated bars), so
decisions read **identical-shaped bars** in research, backtest, and live.
`DataSourceProtocol` lives in `quant.venue.base` (the venue owns its data
source); it is re-exported as `DataHandlerProtocol` in `quant.core.protocols`.
Any handler that implements it drops into a venue and a strategy unchanged.

A request is a typed `Feed(symbol, venue, datatype, cadence)` (defined in
`quant.data._shapes` alongside `BARS_COLUMNS` and `normalize_bars_frame`), not
a bare ticker — so the handler returns bars for a specific instrument at a
specific cadence with the canonical OHLCV shape. The ticker-based REST method
`get_historical_data` (argued by ``ticker``, ``start``, ``end``, ``interval``)
lives **only** on `AlpacaDataHandler` as its own broker method (its body is the
cache/REST engine behind the per-feed store); it is never the protocol/strategy
seam.

## Invariants (do not break without discussion)

1. **One shape for live, backtest, and offline.** Same `Feed` and
   `[start, end]` range → every handler returns frames with the same column
   names (`BARS_COLUMNS`, pinned by `normalize_bars_frame`) and the same
   timestamp normalization (tz-naive UTC). A handler for an instrument with no
   corporate-action adjustments accepts and ignores the `adjustment` argument.
2. **Adjusted bars are the decision surface.** Signals run on adjusted bars
   only; `Raw_Close` is backtest-only execution, never readable on the live
   decision path.
3. **Only fully-settled bars are served.** The live in-memory store appends a
   bucket only when all its members have arrived — a partially formed bar is
   never visible to a read. Reads never get a bar newer than the live stream
   has closed; the backtest handler likewise trims still-forming bars at `end`.
4. **The store is bounded per feed.** `MemBarsAggregator` keeps a capped ring
   per feed (oldest evicted at capacity) and answers window reads as a
   contiguous settled slice; an in-progress append is never observed partial.
5. **Persistent cache is byte-stable.** Fetched history is cached to disk per
   (feed identity); `use_cache=True` serves cached windows without re-fetching
   and the cached frame equals the one a fetch would return.
6. **Cache root is machine-level, never repo-local.** The cache lives at one
   user-writable root shared by all checkouts: `QI_CACHE_DIR` if set, else
   `~/.qi/cache` (POSIX) or `%LOCALAPPDATA%/qi/cache` (Windows). The default is
   never inside the repository, so worktrees and clones share one populated
   cache; an explicit `cache_dir` overrides resolution per handler.

## Where it lives

| Path | Responsibility |
|---|---|
| `quant/src/quant/venue/base.py` | `DataSourceProtocol` — the data primitive's contract (`get_data(feed, ...)`) |
| `quant/src/quant/core/protocols.py` | `DataHandlerProtocol` — re-export of `DataSourceProtocol` |
| `quant/src/quant/data/_shapes.py` | `Feed` / `BARS_COLUMNS` / `normalize_bars_frame` |
| `quant/src/quant/data/data_handler.py` | `AlpacaDataHandler` — live handler: streams + REST + persistent cache + MemBars store |
| `quant/src/quant/data/ws/aggregator.py` | `MemBarsAggregator` — bounded per-feed ring (warm/backfill producers) |
| `quant/src/quant/backtest/backtest_data_handler.py` | `BacktestDataHandler` — windowed views of pre-loaded frames |
| `quant/src/quant/data/synthetic_data_handler.py` | `SyntheticDataHandler` — deterministic offline bars (no network/keys) |
| `quant/src/quant/data/_times.py` | canonical tz-naive UTC timestamp normalization |

## Quickstart — the data primitive offline

```python
import pandas as pd

from quant.data import Feed, SyntheticDataHandler
from quant.venue import BacktestVenue
from quant.venue.base import DataSourceProtocol

# A typed feed every handler fulfills: (venue, symbol, datatype, cadence).
feed = Feed(symbol="SPY", venue="backtest", cadence="1d")

# Any object implementing the protocol is a data source. SyntheticDataHandler is
# the offline, keyless example (deterministic generated bars).
source = SyntheticDataHandler()
assert isinstance(source, DataSourceProtocol)   # runtime-checkable

# A venue owns its data source; the strategy's fetch reads bars through it.
venue = BacktestVenue(data_source=source)
df = venue.data_source.get_data(feed, "2024-01-02", "2024-03-29")
print(df.columns.tolist())          # Open/High/Low/Close/Volume
print(df.Close.iloc[-1])            # last synthetic close
```

The same `get_data(feed, start, end)` call works against `AlpacaDataHandler`
(live — streams/backfill producers + cache/MemBars) and `BacktestDataHandler`
(backtest — `searchsorted` windows over pre-loaded frames). `adjustment` is
tolerated even for instruments with no corporate actions, and the tz-naive-UTC
index matches all roots for the same feed/range.

## Extension points

- **New data source** (a provider, a local parquet store, an event replay):
  implement `DataSourceProtocol` (`get_data(feed, start, end)`) and drop it
  into a venue / strategy. The run stays deterministic as long as bars are
  adjusted (see `agents/decision-engine.md`).
- **Another live fast path / admission policy** — build on the cache + in-memory
  store behind the protocol; only the handler changes.
- **Registration/discovery** — as the sibling of the strategy registry, data
  sources resolve by name; a `quant.datasources` entry-point group lets an
  external distribution register one with no SDK change (offers are declared as
  `Feed` objects).

## Verify

The quickstart above was validated by executing its code paths (`uv run python -
<<'PY' ... PY`): the `DataSourceProtocol` runtime check, the venue-owned
`data_source.get_data(feed, ...)` call, and the column / shape assertions
matched.
