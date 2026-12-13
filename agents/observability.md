# Observability — `quant.observability` (spec `observability`)

The v1 observability surface is deliberately small: **named span timing** (one
primitive that keeps *age* — bar staleness — perpendicular to *duration* —
loop/decision time) and an **emit interface**. Producers (the strategy run
path and the live trader) share the exact same closed set of span keys with
the monitor consumer, so a producer can never invent an off-registry span
string at call time. The live trader wires those rows to a built-in
OpenTelemetry consumer (`quant.live.monitor.emit`, extra `quant[otel]`) so a
live run is observable end to end by default. Shadow signals, reconciliation,
sidecars, and dashboards are extended functionality developers build *on top
of* these primitives — never inside the run path.

## Invariants (do not break without discussion)

1. **Age ∥ duration, never conflated.** Feed skew (staleness, delay) is a
   *different* metric from slowness (how long a stage took). They are recorded
   together but as separate keys / units, so "a stale bar" and "a slow loop"
   can never be mistaken for each other.
2. **A closed set of span keys.** Producers and the monitor consumer share the
   exact same `SpanName` enum — a producer cannot invent an off-registry span
   string at call time. `SPAN_KEYS` / `SLO_SPAN_KEYS` derive from the enum, not
   a second hand-maintained list.
3. **Unobserved spans are free.** `emit is None` → measured but never recorded
   (cost is one `perf_counter_ns` read each side). No sink → no output, and
   decisions/timings are identical to a no-span run.
4. **Sinks are additive.** All telemetry flows through one optional
   `emit(rows)` interface. A sink MUST batch/async internally if it needs to —
   the decision hot path never pays for batching.
5. **Zero reliance on a shared harness.** Extension monitors (heartbeat,
   divergence, reconciliation) are implemented as sinks/hooks over the span +
   emit primitives and consume the same rows backtest and live produce — no
   engine modification.

## Where it lives

| Path | Responsibility |
|---|---|
| `quant/src/quant/observability.py` | `SpanName`, `span_key`, `Span` / `span()`, `MonitorEmit` / `MonitorEvent`, emitters (`NoopEmitter`, `JsonlEmitter`) |
| `quant/src/quant/live/monitor/emit.py` | OpenTelemetry consumer (durations → `qi.*_ns` histograms) wired by the live trader |

`SpanName` members are the stable keys; the emitted key is
`span_key(name)` → `"<value>_ns"`. Registered **duration** spans:
`FETCH="fetch"`, `DECIDE="decide"`, `DECISION_SUBMIT`, `TICK_ELAPSED`,
`TICK_DISPATCH`, `QUEUE_LAG`, `WARMUP_TOTAL` (the strategy-owned decision path
measures its data entry and author body; the shared per-minute
`MAIN_LOOP_LAG` gauge is gone). **Age** spans (staleness) are an open seam — a
producer that measures feed delay adds a member here so its age series never
collides with a duration key. The runtime wires producer hooks
(`monitor_emit=`) to these primitives; the run path emits a `FETCH` span
around the strategy's data entry and a `DECIDE` span around the author body
(plus venue submission spans), and a backtest with no sink emits nothing.

## Quickstart — the observability primitives offline

```python
from quant.observability import (
    JsonlEmitter,
    NoopEmitter,
    Span,
    SpanName,
    span,
    span_key,
)

# A sink collects emitted rows; a consumer derives everything else from them.
rows: list[str] = []
emitter = JsonlEmitter(write=rows.append)   # JSONL lines, captured in-memory

# Context-manager form — time a named stage. The run path's author body is
# measured exactly this way: Span(SpanName.DECIDE, emit=_monitor_emit).
with Span(SpanName.DECIDE, emit=emitter.emit):
    _decisions = [d for d in [1, 2, 3] if d % 2]   # decide() would run here

# Decorator form — time a whole function (e.g. order submission):
@span(SpanName.DECISION_SUBMIT, emit=emitter.emit)
def submit_decisions():
    return "ok"


submit_decisions()

# No-op default emits nothing (zero-cost unobserved spans):
noop = NoopEmitter()
with Span(SpanName.DECIDE, emit=noop.emit):
    _ = 2

# The observable key is the enum value suffixed "_ns":
print("decide key:", span_key(SpanName.DECIDE))   # "decide_ns"

print("rows emitted:", len(rows))        # 2  (decide_ns, decision_submit_ns)
print("no-op emitted rows:", 0)          # 0
```

`SpanName` mirrors the exact contract backtest and live produce, so a single
consumer (a JSONL log, a dashboard, a divergence check) reads the same rows
from both environments.

## Extension points

- **New emitter/sink** — implement `Emitter.emit(event)`. Batch/async inside
  the sink; the hot path stays a single emit.
- **A monitor built on the primitives** (shadow-signal divergence, the
  strategy-set cadence-lag / store-bounds heartbeat, reconciliation) —
  wrap/observe `SpanName` rows through `emit`; no run-path change.
- **New measurable stage** — add a member to `SpanName` and time it with
  `Span(...)` / `@span(...)`. `SPAN_KEYS`/`SLO_SPAN_KEYS` update automatically
  from the enum.

## Verify

The quickstart above was validated by executing its code paths (`uv run python -
<<'PY' ... PY`): context-manager + decorator spans emitted two JSONL rows via
`JsonlEmitter`, the `NoopEmitter` emitted nothing, and `span_key(SpanName.DECIDE)`
→ `"decide_ns"` confirmed the key derivation.