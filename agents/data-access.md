# Data access — `quant.data` (spec `data-access`)

Data is the primitive every strategy touches regardless of venue or asset. There
is **no shared data protocol**: each handler is a concrete source, and a
strategy calls whatever the handler its host injected offers. The shipped
handlers — the live `AlpacaDataHandler` (live bar stream + persistent cache +
in-memory store), the backtest `BacktestDataHandler` (a replay over the run
window), and the offline `SyntheticDataHandler` — all offer the same two
surfaces over their own series:

- **`feed(instrument, kind, cadence, *, lookback=None, since=None)`** — the
  decision read: an async iterator of `(frame, stamp)` pairs, one per settled
  bar, ascending. `stamp` is the settled bar's open stamp (the event's decision
  instant), and `frame` is the handler's closed slice of
  `[closed - lookback, closed]`, so the frame's right edge trails the stamp by
  the closed-bar rule.
- **`get_data(instrument, kind, cadence, start, end, *, use_cache=True)`** —
  the research read: a pull of the bars that exist in a window (the
  backtester's loader, the equity curve, a benchmark).

Data lives in this leaf. A **venue never holds or serves data** — it is
identity, session, account, and execution only.

Bars are for analysis; execution prices itself. A fill price comes from the
market at the fill instant, resolved inside the venue's execution client (a
host-injected quote/trade tape in backtest, the broker's fill in live), so this
leaf ships no quote surface for execution to read and a bar price only ever
stands in for a quote the run did not record.

## Invariants (do not break without discussion)

1. **No shared data interface.** There is no data protocol, no declared
   subscription type, and no `stream`/`Bar`/`Datatype` abstraction shared
   across handlers. `self.data` on a strategy is typed `Any` on purpose: the
   strategy and its host agree on a concrete handler, not on a protocol.
2. **One shape across live, backtest, and offline.** The same
   `(instrument, kind, cadence)` read returns frames carrying the canonical
   bar columns (`BARS_COLUMNS`, enforced by `validate_bars`) and the canonical
   naive-UTC index, in every handler.
3. **Adjusted bars are the decision surface.** `kind="bars"` is the adjusted
   series decisions run on; `kind="raw_bars"` is the unadjusted series
   backtest execution prices from. `Raw_Close` is never readable on the live
   decision path. A handler asked for a kind it cannot answer raises.
4. **Only fully settled bars are served.** The live in-memory store appends a
   bucket only when all its minutes have arrived, so a partially formed bar is
   never visible; a bounded read stops at the last bar closed as of its end
   bound; the replay handlers apply the same closed-bar rule, so a fed frame
   and a pulled frame cannot disagree about which bars had closed.
5. **Waiting is the handler's job.** The live feed hands a frame over when its
   aggregator settles a bucket; the replay feeds hand over bars they already
   hold. Nothing on the consumer path sleeps, polls a clock, or re-reads the
   store to discover that a bar closed.
6. **Answers come from memory when covered, else cache/REST with a log.** A
   read covered by a seeded store or resident frame is answered without disk
   or network; a miss falls back to cache/REST and logs the miss.
7. **Persistent cache is byte-stable.** Fetched history is cached to disk keyed
   by provider, symbol, cadence, and adjustment space; `use_cache=True` serves
   cached windows without re-fetching and the cached frame equals the one a
   fetch would return.
8. **Cache root is machine-level, never repo-local.** The cache lives at one
   user-writable root shared by all checkouts: `QI_CACHE_DIR` if set, else
   `~/.qi/cache` (POSIX) or `%LOCALAPPDATA%/qi/cache` (Windows). An explicit
   `cache_dir` overrides resolution per handler.

## Where it lives

| Path | Responsibility |
|---|---|
| `quant/src/quant/data/data_handler.py` | `AlpacaDataHandler` — live handler: `feed` off the settled bar stream, `get_data` into REST + cache + in-memory store |
| `quant/src/quant/backtest/backtest_data_handler.py` | `BacktestDataHandler` — replay of a lazily loaded resident frame (`feed` and `get_data`) |
| `quant/src/quant/data/synthetic_data_handler.py` | `SyntheticDataHandler` — deterministic offline bars (no network, no keys) |
| `quant/src/quant/data/_frames.py` | `replay_frames` / `closed_window` — the one replay rule both offline feeds share |
| `quant/src/quant/data/_registry.py` | `get_datasource` / `register_datasource` / `find_sources` (built-ins `alpaca`, `backtest`) |
| `quant/src/quant/data/_times.py` | canonical tz-naive UTC timestamp normalization |
| `quant/src/quant/data/cache/` | persistent disk cache behind the live handler |

## Quickstart — the data primitive offline

```python
import asyncio

import pandas as pd

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.data import SyntheticDataHandler
from quant.instruments import EquityInstrument

instrument = EquityInstrument(symbol="SPY", venue="backtest")

# A research read: the bars that exist in a window (no network, no keys).
source = SyntheticDataHandler()
df = source.get_data(instrument, "bars", "1d", "2024-01-02", "2024-01-10")
print(df.columns.tolist())      # Open/High/Low/Close/Volume
print(len(df))

# A decision feed: one (frame, stamp) item per settled bar, ascending. The
# frame ends at the last bar closed as of the bar's open stamp, so its right
# edge trails the stamp.
idx = pd.date_range("2024-01-02 08:00", periods=6, freq="1h")
frame = pd.DataFrame(
    {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 1000.0},
    index=idx,
)
replay = BacktestDataHandler(frames={("SPY", "bars", "1h"): frame})

async def first_items():
    out = []
    async for bars, stamp in replay.feed(
        instrument, "bars", "1h", lookback=pd.Timedelta(hours=2)
    ):
        out.append((stamp, len(bars)))
    return out

print(asyncio.run(first_items()))
# [(2024-01-02 08:00:00, 0), (2024-01-02 09:00:00, 0),
#  (2024-01-02 10:00:00, 1), (2024-01-02 11:00:00, 2),
#  (2024-01-02 12:00:00, 2), (2024-01-02 13:00:00, 2)]
```

The same two calls work against `AlpacaDataHandler` (live: `feed` off the
settled bar stream, `get_data` into REST plus the disk cache and in-memory
store) and against `BacktestDataHandler` (backtest: `searchsorted` windows over
a resident frame). `SyntheticDataHandler` is the keyless third.

## Extension points

- **New data backend** (a provider, a local parquet store, an event replay):
  write a concrete handler with `feed` and `get_data` over your series, then
  hand it to the run — the backtester takes any handler as its
  `data_handler`, and the live trader builds the one its venue needs. Declare
  the `kinds` you answer and raise on a kind you do not.
- **Register it by name** — `register_datasource("my_backend", factory, offers=...)`
  with the `(venue, symbol, kind, cadence)` read keys you serve, or publish it
  under the `quant.datasources` entry-point group, so config can select it by
  name with no SDK change.
- **Another live fast path / admission policy** — build on the cache and the
  in-memory store behind `get_data`; only the handler changes.
