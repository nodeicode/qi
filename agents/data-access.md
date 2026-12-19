# Data access — `quant.data` + `DataSourceProtocol` (spec `data-access`)

Data is the primitive every strategy touches regardless of venue or asset. The
SDK exposes **one** protocol — `DataSourceProtocol.get_data(subscription,
start, end, ...) -> DataFrame` — fulfilled by the live handlers (Alpaca or
Databento: REST + persistent cache + in-memory fast path), the backtest handler
(windowed views of pre-loaded frames), and the offline synthetic handler
(generated bars), so decisions read **identical-shaped** data in research,
backtest, and live. `DataSourceProtocol` lives in `quant.venue.base` (the venue
owns its data source); it is re-exported as `DataHandlerProtocol` in
`quant.core.protocols`. Any handler that implements it drops into a venue and
an engine unchanged.

A request is a typed `Subscription(instrument, datatype, cadence)` (defined in
`quant.data.subscription`), not a bare ticker — so the handler returns data for
a specific instrument at a specific cadence. `bars` is the engine's decision
datatype; the same typed surface also carries `quotes`, `spreads`,
`option_chain`, and `order_book` for research and execution inputs. Canonical
output shapes live in `quant.data.market_data`, and a provider that cannot
publish a datatype raises `DataCapabilityError` instead of returning a
differently-shaped frame. The ticker-based REST method `get_historical_data`
(argued by ``ticker``, ``start``, ``end``, ``interval``) lives **only** on the
live handler as its own broker method (and its subscription form `get_data`
routes into it); it is never the protocol/engine seam.

## Invariants (do not break without discussion)

1. **One shape for live, backtest, and offline.** Same `Subscription` and
   `[start, end]` range → every handler returns frames with the same column
   names (`BARS_COLUMNS`, pinned by `normalize_bars_frame`) and the same
   timestamp normalization (tz-naive UTC). A handler for an instrument with no
   corporate-action adjustments accepts and ignores the `adjustment` argument.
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
6. **Capability honesty.** A provider publishes only what it can actually
   deliver; `capabilities()` declares datatypes, maximum book depth, and whether
   quotes/chains are historical or snapshot-only. Unsupported combinations raise
   `DataCapabilityError` rather than an empty frame (an empty frame is
   indistinguishable from a quiet market).
7. **Futures are not filtered as equities.** The equity RTH mask (09:30-16:00
   ET) applies only to equity instruments and equity options. Futures and
   futures options keep their full session; `get_data` derives the flag from the
   typed instrument, and the live aggregator follows the declared basket.
8. **Cache root is machine-level, never repo-local.** The cache lives at one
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
| `quant/src/quant/data/market_data.py` | canonical shapes for quotes/books/chains/spreads, `OptionChainQuery`, capability errors |
| `quant/src/quant/data/spreads.py` | `SpreadSpec` / `SpreadLeg` and leg-quote spread composition |
| `quant/src/quant/data/providers/` | vendor adapters (`alpaca.py`, `databento.py`) behind one provider contract |
| `quant/src/quant/data/data_handler.py` | `AlpacaDataHandler` / `DatabentoDataHandler` — live handlers: REST + cache + MemBars + typed datatype dispatch |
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
`AlpacaDataHandler` / `DatabentoDataHandler` (live) and `BacktestDataHandler`
(backtest — `searchsorted` windows over pre-loaded frames). `adjustment` is
tolerated even for instruments with no corporate actions, and the tz-naive-UTC
index matches all roots for the same subscription/range.

## Datatypes beyond bars

| Datatype | Canonical shape | Alpaca | Databento |
|---|---|---|---|
| `bars` | `BARS_COLUMNS` | equities/options (no futures) | equities, futures, options, options on futures |
| `quotes` | `QUOTE_COLUMNS` | historical equities; latest option snapshot | historical top-of-book for any dataset |
| `spreads` | `QUOTE_COLUMNS` (one synthetic quote) | composed from leg quotes | composed from leg quotes (legs may be native spread symbols) |
| `option_chain` | `OPTION_CHAIN_COLUMNS` | current snapshot only | historical definitions + quotes; greeks NaN |
| `order_book` | `ORDER_BOOK_COLUMNS` | one-level snapshot from the latest quote | L2 depth up to 10 levels |

```python
from quant.data import (
    Datatype, OptionChainQuery, SpreadLeg, SpreadSpec, Subscription,
)
from quant.data.data_handler import DatabentoDataHandler
from quant.instruments import EquityInstrument, FutureInstrument

handler = DatabentoDataHandler()  # reads DATABENTO_API_KEY from the environment

future = FutureInstrument(symbol="ES.c.0", venue="CME")
bars = handler.get_data(
    Subscription(future, Datatype.BARS, "1h"), "2024-01-02", "2024-01-05"
)  # full 24h session, continuous contract

spy = EquityInstrument(symbol="SPY", venue="OPRA")
chain = handler.get_option_chain(
    OptionChainQuery(
        underlying=spy,
        start="2024-01-02",
        end="2024-01-03",
        expiration_gte="2024-01-01",
        limit=50,
    )
)

calendar = SpreadSpec(
    symbol="ES-CAL",
    venue="CME",
    legs=(
        SpreadLeg(FutureInstrument(symbol="ESH4", venue="CME"), 1.0, "short"),
        SpreadLeg(FutureInstrument(symbol="ESM4", venue="CME"), 1.0, "long"),
    ),
)
spread_quotes = handler.get_spreads(calendar, "2024-01-02", "2024-01-05")

book = handler.get_data(
    Subscription(spy, Datatype.ORDER_BOOK, "1m"), "2024-01-02", "2024-01-03"
)
```

Provider differences are explicit, not hidden: Alpaca has no futures and no
Level-2 equity depth, so `capabilities()` reports depth 1 and the adapter raises
`DataCapabilityError` for `depth>1`; Alpaca option quotes are snapshot-only, so
`latest=True` is required. Databento has no greeks in its historical schemas,
so those chain columns are NaN and a strategy computes them itself.

Dataset routing for Databento is derived from the typed instrument: futures and
options on futures go to `GLBX.MDP3`; equity options go to `OPRA.PILLAR`;
equities go to a venue-mapped dataset (`XNAS.ITCH` by default); continuous
symbols such as `ES.c.0` use `continuous` symbology; an option chain uses the
parent symbol `ROOT.OPT`. Override the mapping per handler with
`dataset_by_venue={"NASDAQ": "EQUS.MINI"}`.

## Extension points

- **New data source** (a provider, a local parquet store, an event replay):
  implement `DataSourceProtocol` (`get_data(subscription, start, end)`) and
  drop it into a venue / engine. The engine stays deterministic as long as
  bars are adjusted + bar-driven. To add a vendor datatype adapter behind the
  live handler, implement `quant.data.providers.base.MarketDataProvider`
  (capabilities + quotes/chain/book) and select it by provider name.
- **Another datatype** — add a `Datatype` member, a canonical column tuple and
  normalizer in `market_data.py`, a provider method, and a `get_data` branch;
  the existing typed-subscription and capability machinery carries it through.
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