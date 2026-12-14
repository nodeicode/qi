# StrategyBase — event-driven, strategy-driven Qi (plan)

Status: agreed design. This plan supersedes the `strategy-owning-run` rework's
data churn. Goal: **remove the engine and make the strategy drive the loop**,
with minimal, surgical changes. No Subscription→Feed rename, no data-layer
re-key, no new port objects. The public data surface stays exactly as shipped
(`Subscription`-keyed `get_data` + the `ws/` settle machinery); the strategy
pattern is layered on top with natural arguments.

## 1. The one idea

Today every decision flows through `quant/core/engine.py::TradingEngine` (node
pipeline: ResolveSubscriptions → DetermineDue → GateBySession → ServeData →
ShapeEvents → decide → Submit → Transcript) with engine-side buffers, cadence
gates, transcript, and `warmup`. Delete that. One class — `StrategyBase` — owns
the whole pipeline: `fetch` (data entry), `decide` (author body), `run` (the
loop). Backtest and live execute the **same `run`**; only the venue differs.

## 2. The strategy pattern (agreed semantic)

`fetch` is an **async generator** — the single strategy-authored method that
matters. It decides *when it fires* and *what data it pulls*:

- **Subscribe to channels** where data is event-driven (live bars/quotes settle
  → producer pub-ishes → the strategy's `await` wakes; microsecond latency, no
  polling anywhere in the consumer path — not per-second, not otherwise).
- **Pull point reads** (`venue.get_data` / `venue.get_quote`) for windows,
  warmup, backfill, or "quote at the bar close" style reads.
- **Scheduled data** (FRED once a day, 1d bars at a fixed mark) uses a
  **producer-side deadline timer** that pub-ishes at the mark; the strategy
  stays clock-free.

```python
class StrategyBase:
    async def fetch(self, venue, *, stop=None) -> AsyncIterator[Delivered]:
        # strategy-authored: subscribe channels + point reads, yield Delivered
        raise NotImplementedError

    def decide(self, data, portfolio) -> list[Order]:
        raise NotImplementedError

    async def run(self, venue, *, stop=None) -> list[dict]:
        # thin: consume fetch serially, _dispatch per frame -> records
        ...

    def _dispatch(self, delivered, venue):   # session-gated decide -> submit -> record
```

## 3. Data semantics — what we do NOT do

- **No `Feed` concept.** The previous rework renamed `Subscription` → `Feed`
  across ~22 data files (handlers, cache, registry, ws aggregator). That was
  senseless churn — both objects are the same `(instrument, datatype, cadence)`
  key, and the ideal was to *remove the strategy-facing declaration*, not rename
  the key. On the surgical branch: the data layer keeps its shipped `Subscription`
  key and `get_data(subscription, start, end)` surface.
- **No feeds list on the strategy config.** The strategy never declares data; it
  names it naturally per call:
  `venue.subscribe(instrument, datatype="bars", cadence="15m")` /
  `venue.get_data(instrument, start, end, cadence="15m")`. The venue maps these
  to its internal `Subscription` (or a thin subscribe overlay on the `ws/`
  machinery). `Feed`/`Subscription` remain data-layer internals only.
- **No cadence config, no timeline(), no ad-hoc timer in the strategy.** Cadence
  is chosen per `subscribe` call; the schedule generator lives in `fetch` when
  needed (marks as a pure-time helper), never mandated.

## 4. Venue = the only object the strategy touches

The strategy receives `venue` and nothing else. The venue exposes:

| Surface | Purpose |
|---|---|
| `venue.subscribe(target, *, kind="bars", cadence=None, stop=None)` | async iterator of `SettledBar`/`SettledQuote`/`SettledSeriesPoint`; live = settle fan-out (event-driven), backtest = deterministic replay. Session gating happens here (producer-side). |
| `venue.get_data(target, start, end, *, cadence=...)` | window read (warmup/backfill/point); always available whether or not a stream exists. |
| `venue.get_quote(target, *, at=None)` | point snapshot ("latest at bar close"). |
| `venue.execution_client.submit(order, now=, cadence=)` | final order execution (unchanged seam). |

`Settled*` item types are new tiny frozen dataclasses (symbol, timestamp/OHLCV,
time_closed; quote bid/ask/mid; series point) added to the data layer — additive,
not a rename.

## 5. What the surgical branch changes (minimal set)

**New / rewritten (strategy pattern only):**
- `quant/src/quant/core/strategy.py` — `StrategyBase` (fetch/decide/run,
  `Delivered`, records, `_merge` helper, backfill).
- `quant/src/quant/strategies/example_equity/strategy.py` — `fetch` as a
  bars-subscriber over `venue.subscribe` + `get_data` lookback; `decide`
  unchanged (MA 10/30, ~0.95 sizing) so goldens keep their trades/equity.
- `quant/src/quant/core/__init__.py` — export `StrategyBase`.
- `quant/src/quant/venue/base.py` — add the `subscribe`/`get_quote`/natural
  `get_data` surface (thin; builds the internal Subscription key). No key rename.
- `quant/src/quant/strategies/base.py` — fold `Strategy` into
  `StrategyBase` (terminal `quant.strategies` keeps layering).
- `quant/src/quant/live/trader.py` — thin supervisor: drop `self.engines`,
  `process_strategy` delegation, dispatch/warmup glue, per-minute heartbeat;
  spawn one `asyncio.run(strategy.run(venue, stop))` per strategy.
- `quant/src/quant/backtest/backtester.py` — collapse to
  `records = asyncio.run(strategy.run(venue))` over the handler's deterministic
  `subscribe` replay; keep the fill-clock manage-frame seeding and metrics.

**Deleted:**
- `quant/src/quant/core/engine.py` (`TradingEngine`, `process_strategy`,
  `warmup`, `submit_decisions`, transcript, `_buffers`).
- `quant/src/quant/core/nodes.py` (whole node pipeline).
- `StrategyProtocol` from `quant/core/protocols.py` (keep the
  `DataHandlerProtocol`/`PositionDict` re-exports; re-point consumers).
- Engine-driven config fields (`node_bodies`, `data_adapters`) and their
  validation; no subscription/feeds declaration added.

**Data layer:** untouched except additive `Settled*` types + a thin live
subscribe hook on the existing settle path (`loop.call_soon_threadsafe` into
per-subscriber asyncio queues after `append_settled`/`_finalize`) — on the order
of a few dozen lines, not a re-key.

## 6. Determinism

Backtest `venue.subscribe` = deterministic replay of the settled frames
(closed-bar trimmed); `fetch` + `_dispatch` pure over that order. Two-process /
golden / parity suites re-pin on `strategy.records` (record drops the feed key).
Trades/equity stay byte-identical to the shipped goldens.

## 7. Invariants kept

One pipeline = the same `StrategyBase.run` in backtest and live, only the venue
differs. Adjusted-bar invariant. Determinism load-bearing. Import layering
(`quant.utils` leaf; `quant.backtest`/`quant.strategies` terminal). Strategy
never polls; producers own timing. Comments self-contained (no plan refs).

## 8. Out of scope

No 9th primitive. No change to config backend (`ConfigSync`). No change to
portfolio/position accounting. No quote/FRED *handlers* yet — the `Settled*` item
types and subscribe shape make them additive later.
