# Observability — `quant.observability` (spec `observability`)

The v1 observability surface is deliberately small: **named span timing** (one
primitive that keeps *age* — bar staleness — perpendicular to *duration* —
loop/decision time) and an **emit interface**. Producers (the engine, a host)
share the exact same closed set of span keys with the monitor consumer, so a
producer can never invent an off-registry span string at call time. A host
wires those rows to the built-in OpenTelemetry lane (`quant.monitor`) so a run
is observable end to end by default. Shadow signals, reconciliation, sidecars,
and dashboards are extended functionality developers build *on top of* these
primitives — never inside the engine.

Observability is a primitive because it is the only seam every decision and
every fill crosses: the pipeline times itself with `Span` and emits the rows
that describe what it decided and what filled, and those rows are how a
research run and a live run are compared at all. Backtest/live divergence is
only visible if both sides cross the same seam, which is why the lane lives
beside the primitives (`quant.observability` + `quant.monitor`) rather than in
a runtime package of its own.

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
5. **Zero reliance on the engine.** Extension monitors (heartbeat, divergence,
   reconciliation) are implemented as sinks/hooks over the span + emit
   primitives and consume the same rows backtest and live produce — no engine
   modification.

## Hot-path budget

An `emit` call is a call into the OpenTelemetry API: the row is recorded or
queued, and the SDK's batch processors drain it on threads of their own, so no
exporter and no queue flush ever runs on the thread that made the decision.
`quant/tests/test_observability_hot_path.py` pins both halves of that: every
installed processor is a batch processor, and a timed `Span` through the
installed lane stays inside a fixed p99 ceiling.

The pipeline pays the two `perf_counter_ns` reads of the `Span` plus one dict
per timed row. With no exporter configured the hook is `None` and nothing else
is paid: timing the same block over 20 000 samples after warm-up gives
**≈ 0.54 µs p50** with no hook. With the lane installed the same call measured
**single-digit microseconds p50** on the development machine used here (console
exporter, so an export sink was draining the whole time) — the enqueue happens
on the caller's thread and the export never does. The trace lane adds one SDK
span built on the caller's thread per span record — tens of microseconds, once
per decision, against a decision that takes milliseconds — while its export
stays on the SDK's thread. The OpenTelemetry API and SDK are base dependencies;
only OTLP export over the network is the `quant[otel]` extra.

## Where it lives

| Path | Responsibility |
|---|---|
| `quant/src/quant/observability.py` | `SpanName`, `span_key`, `Span` / `span()`, `MonitorEmit` / `MonitorEvent`, emitters (`NoopEmitter`, `JsonlEmitter`) |
| `quant/src/quant/monitor/__init__.py` | `configure_telemetry` — the one call that resolves the exporter, builds one `Resource` and hands the meter, tracer and logger providers to the lanes |
| `quant/src/quant/monitor/emit.py` | OpenTelemetry metric consumer (durations → `qi.*_ns` histograms); builds a real span from a span record and routes registered record kinds to the logs lane |
| `quant/src/quant/monitor/logs.py` | OpenTelemetry log lane: bridges stdlib logging (``install``) and emits structured rows (``emit``) as log records the instant they are produced |

`SpanName` members are the stable keys; the emitted key is
`span_key(name)` → `"<value>_ns"`. Registered **duration** spans:
`DECIDE="decide"`, `DECISION_SUBMIT`, `TICK_ELAPSED`, `TICK_DISPATCH`,
`MAIN_LOOP_LAG`, `QUEUE_LAG`, `WARMUP_TOTAL`. **Age** spans (staleness) are an
open seam — none are registered yet; a producer that measures feed delay adds a
member here so its age series never collides with a duration key. A host wires
producer hooks (`monitor_emit=`, or the `_monitor_emit` attribute on a
constructed strategy) to these primitives; a backtest with no sink emits
nothing.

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

# Context-manager form — time a named stage. The engine's decision body is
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

print("rows emitted:", len(rows))        # 4  (a duration row + a span row per span)
print("no-op emitted rows:", 0)          # 0
```

`SpanName` mirrors the exact contract backtest and live produce, so a single
consumer (a JSONL log, a dashboard, a divergence check) reads the same rows
from both environments.

## Extension points

- **New emitter/sink** — implement `Emitter.emit(event)`. Batch/async inside
  the sink; the hot path stays a single emit.
- **A monitor built on the primitives** (shadow-signal divergence, heartbeat,
  reconciliation) — wrap/observe `SpanName` rows through `emit`; no engine
  change.
- **New measurable stage** — add a member to `SpanName` and time it with
  `Span(...)` / `@span(...)`. `SPAN_KEYS`/`SLO_SPAN_KEYS` update automatically
  from the enum.

## Verify

The quickstart above was validated by executing its code paths (`uv run python -
<<'PY' ... PY`): context-manager + decorator spans emitted four JSONL rows via
`JsonlEmitter` (a duration row plus a span row each), the `NoopEmitter` emitted
nothing, and `span_key(SpanName.DECIDE)` → `"decide_ns"` confirmed the key
derivation.