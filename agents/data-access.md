# Data access — `quant.data` (spec `data-access`)

Data is the primitive every strategy touches regardless of venue or asset. The
SDK exposes **one plain read** — `get_data(instrument, kind, cadence, start,
end) -> DataFrame` — implemented by concrete handlers: the live handler (REST +
persistent cache + an in-memory store fed by a stream), the backtest replay
handler (windows over a lazily-loaded resident frame), and the offline
synthetic handler (deterministic generated bars). There is no protocol class to
subclass and no `Subscription` value to construct: a strategy holds the
handlers it reads as its own attributes and calls that read directly, so
decisions read **identical-shaped bars** in research, backtest, and live.

`kind` names **which series** a read wants, not a column layout: `bars` is the
adjusted series, `raw_bars` the unadjusted one. Each handler publishes what it
can answer in a `kinds` tuple and rejects anything else.

## Invariants (do not break without discussion)

1. **One shape for live, backtest, and offline.** Same handler read semantics →
   every handler returns frames carrying the same column names
   (`BARS_COLUMNS`: `Open`, `High`, `Low`, `Close`, `Volume` — enforced by
   `validate_bars`, which orders them first, keeps any extra column the source
   publishes after them, and refuses a frame missing one) and the same tz-naive
   UTC index.
2. **Adjusted bars are the decision surface.** Signals run on adjusted `bars`
   only; `raw_bars` is execution's series, never readable on the live decision
   path.
3. **Only closed bars are served.** The live in-memory store appends a bucket
   only when all its minutes have arrived — a partially formed bar is never
   visible to a read, and a read never gets a bar newer than the stream has
   closed. The replay handler applies the same rule: it trims to the last bar
   closed at `end` (`closed_bar_asof`), daily windows dropping the still-forming
   session bar.
4. **Ownership is the strategy's.** `StrategyBase` has no data slot and no
   `data=` keyword; the venue serves no data. A strategy that reads owns the
   handler(s) and takes them as constructor keywords; a host builds it with
   them through the construction instruction its registry entry declares.
5. **Answers come from memory when covered, else cache/REST with a log.** A
   request covered by the in-memory store is answered without disk or network; a
   miss falls back to cache/REST and logs the miss.
6. **Persistent cache is byte-stable and series-keyed.** Fetched history is
   cached per (provider, symbol, interval, adjustment); `use_cache=True` serves
   cached windows without re-fetching and the cached frame equals the one a
   fetch would return.
7. **Cache root is machine-level, never repo-local.** The cache lives at one
   user-writable root shared by all checkouts: `QI_CACHE_DIR` if set, else
   `~/.qi/cache` (POSIX) or `%LOCALAPPDATA%/qi/cache` (Windows). The default is
   never inside the repository, so worktrees and clones share one populated
   cache; an explicit `cache_dir` overrides resolution per handler.

## Where it lives

| Path | Responsibility |
|---|---|
| `quant/src/quant/data/data_handler.py` | `AlpacaDataHandler` — live handler: REST (`get_historical_data`) + persistent cache + in-memory store; `kinds = ("bars", "raw_bars")` |
| `quant/src/quant/data/ws/` | the live stream: minute buckets, the settled-bar aggregator (`MemBarsAggregator`), the per-symbol worker |
| `quant/src/quant/backtest/backtest_data_handler.py` | `BacktestDataHandler` — replay over a lazily-loaded resident frame; `kinds = ("bars",)` |
| `quant/src/quant/data/synthetic_data_handler.py` | `SyntheticDataHandler` — deterministic offline bars (no network/keys); `kinds = ("bars",)` |
| `quant/src/quant/data/bars.py` | `BARS_COLUMNS` + `validate_bars` — the one frame-shape check |
| `quant/src/quant/data/_times.py` | canonical tz-naive UTC normalization |
| `quant/src/quant/data/_registry.py` | `get_datasource` / `register_datasource` / `find_sources` — name-based resolution and discovery |
| `quant/src/quant/data/cache/` | the on-disk Arrow cache + root resolution |

## Quickstart — the data primitive offline

```python
from quant.data import BARS_COLUMNS, SyntheticDataHandler
from quant.instruments import EquityInstrument

# A concrete handler: no base class, no protocol. `kinds` says what it serves.
instrument = EquityInstrument(symbol="SPY", venue="backtest",
                              price_precision=2, lot_size=1)
source = SyntheticDataHandler()
print(source.kinds)                 # ('bars',)

# One read names the series at the call site: instrument, kind, cadence, window.
df = source.get_data(instrument, "bars", "1d", "2024-01-02", "2024-03-29")
print(df.columns.tolist())          # ['Open', 'High', 'Low', 'Close', 'Volume']
print(tuple(df.columns) == BARS_COLUMNS)   # True
print(df.index.tz)                  # None  (naive UTC)
```

The same read shape works against `AlpacaDataHandler` (live — routes into its
REST `get_historical_data` plus cache and the in-memory store) and
`BacktestDataHandler` (backtest — slices its resident frame and trims the
still-forming bar at `end`). A handler whose `kinds` does not cover the
requested kind raises a `ValueError` naming what it serves rather than
returning an empty frame.

## Extension points

- **New handler** (a provider, a local parquet store, an event replay): write a
  concrete object with `kinds` and
  `get_data(instrument, kind, cadence, start, end, *, use_cache=True)`, and hand
  it to the strategies that read it — construct them with it, or register a
  `build=` instruction a generic host follows. No protocol conformance is required;
  the pipeline stays deterministic as long as the bars it returns are adjusted
  and trimmed to closed bars.
- **Another live fast path / admission policy** — build behind the handler;
  only the handler changes.
- **Registration/discovery** — as the sibling of the venue and strategy
  registries, handlers resolve by name (`get_datasource`) and a
  `quant.datasources` entry-point group lets an external distribution register
  one with no SDK change. A handler MAY declare the
  `(venue, symbol, kind, cadence)` read keys it can fulfil so `find_sources`
  can report which registered handlers answer a given read.

## Verify

The quickstart was validated by executing its code paths: `SyntheticDataHandler`
returns the canonical column tuple for a `bars` read over the requested window
with a tz-naive index, and an unserved kind raises the documented `ValueError`.
The cross-handler shape agreement is guarded by
`quant/tests/data/test_bars_parity.py`.
