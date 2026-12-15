# Design

## D1 — The strategy is the pipeline (`StrategyBase`)

One class owns the decision flow: `StrategyBase` carries the declarative
surface (`name`, `config`, `instruments`, `venue`), an async-generator data
entry `fetch(venue, *, stop, run_start)`, a single author body
`decide(data, portfolio) -> list[Order]`, and an inherited `run(venue)` that
consumes `fetch` and dispatches each frame. Construction rejects a strategy
missing `fetch`/`decide`, a non-`BaseStrategyConfig` config, or an
unregistered venue id — each error names what is missing. `Delivered(data,
now, cadence)` is the minimal frame payload (data + naive-UTC instant +
cadence budget), with no feed identity.

## D2 — `fetch` owns the schedule; producers own timing

The strategy's `fetch` walks the venue-served bar index and yields one
`Delivered` frame per decision — uneven/non-calendar cadences are loop
conditions, not config maps. There is no engine clock; no intra-`fetch` data
fetches beyond lookback windows; no wall-clock reads. The venue session gate
(`_session_allows`, daily-cadence bypass) still bounds the run.

## D3 — The venue is the only environment seam

The venue provides the session calendar, the data source (`BaseVenue.get_data`
proxies to the venue-owned handler), the account access
(`reconstruct_portfolio`), and the execution client
(`submit(order, now=…)` with a venue-owned fill clock). Backtest and live run
the identical `StrategyBase.run`; only the venue differs. `Settled*` item
types and the natural `get_data`/`subscribe` surface are additive seams for
later event-driven live/quote/FRED work — the shipped subscription seam is
unchanged.

## D4 — Deterministic records, streamed instantly

Each dispatched frame appends `{now, decisions, fills}` (no wall clock) to
`strategy.records` — the replay/determinism artifact goldens pin — and streams
the same record to the monitor the instant it is made via `_emit_record`, with
the wall-clock observed-at stamp only on the emitted event. Backtest has no
emit hook → the stream is a zero-cost no-op.

## D5 — Telemetry lanes: metrics carry timings, logs carry records

The `Span`/metrics lane (``qi.*_ns`` histograms) keeps timing; a new logs lane
(`quant.live.monitor.logs`) ships structured record rows (a closed set of
`kind` values, currently `decision`) as OpenTelemetry log records, and bridges
stdlib logging via one in-repo `logging.Handler` (not the deprecated SDK
handler) so every `logger.*` line becomes an OTel log record. Both lanes share
the `quant[otel]` extra and the `QI_MONITOR_EXPORTER` destination; absent the
extra both are no-ops. Export drains on the SDK's own background thread; the
hot path never blocks.

## D6 — One strategy type

`quant/strategies/base.py::Strategy` (a pure annotation-loan from
`StrategyBase`) is folded away: strategies, tests, and docs import
`StrategyBase` from `quant.core`. `LiveStrategyProtocol` typed
loader-stamped identity (`env`/`client_name`) that no consumer read
statically (the venue uses `getattr(…, None)`; the trader never touches those
fields), so it is deleted and the stamped identity is documented in
`strategy_loader.load_strategies` where the stamping happens.

## D7 — No supervisor heartbeat

The per-cycle `monitor_emit({"kind": "heartbeat"})` exported no observable
row (no numeric fields, not a registered record kind) and was not a liveness
signal (a wedged config poll froze it with the loop). Removed; each strategy's
own worker rows carry the monitor plane's view.
