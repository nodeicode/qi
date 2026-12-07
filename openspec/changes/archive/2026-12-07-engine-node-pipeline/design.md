# Design — Engine Node Pipeline

## Context

See `proposal.md` — Why. The reshaped `TradingEngine` (spec `decision-engine`)
runs a correct but inlined linear pipeline in `process_strategy`; the author
seam is loosely typed (`list[Any]`, `Events.bars -> ... | None`,
`ExitIntent.position: Any`, ~66 `None`/`getattr` fallbacks in `engine.py`);
extension requires hand-editing the engine file. This design turns that
method body into **named, typed, acyclic nodes in a pinned order**, with two
strategy-replaceable seams (custom scheduling at `DetermineDue`; a data
adapter at `ServeBars`→`ShapeEvents`), while keeping the venue session gate
pinned. Requirements live in the change's `specs/`.

## Goals / Non-Goals

Goals:
- Same external behavior and same transcript as today — this is a
  restructuring that *must* be byte-parity on the existing goldens.
- A typed node contract (`Input`/`Output` dataclasses, no `Any`, no
  `None` on the seam) so a node is a composable, test-isolated unit.
- Two strategy extension points: custom scheduling, non-subscription data.
- Authored strategy bodies return `list[Order | ExitIntent]`, typed.

Non-Goals:
- A general DAG with arbitrary edges/cycles (that is *not* this design — see
  decisions).
- Moving decisions, sizing, or risk out of the author body (already there).
- Live path feature work (rolling windows, warm start) is not extended.

## Decisions

### D1: Pinned acyclic node pipeline, NOT a general graph

The `process_strategy` body becomes a fixed sequence of nodes:

```
 ResolveSubscriptions
   → DetermineDue          (replaceable: custom scheduling)
   → GateBySession         (PINNED: venue authority)
   → ServeBars             (replaceable: data adapter)
   → ShapeEvents           (events + read-only portfolio)
   → decide               (author body — the one user seam)
   → SubmitDecisions       (venue)
   → Transcript
```

Each node is a dataclass/protocol with typed `Input` and `Output` frames; the
engine runs them in this order for both backtest and live.

Alternatives considered:
- **langgraph / general DAG with cycles** — Rejected. Cyclic traversal and a
  scheduler with degrees of freedom is exactly what lets backtest and live
  drift; determinism (invariant #4) requires fixed order. A general graph
  buys flexibility this system cannot spend without breaking parity.
- **Nautilus-style event-bus actor kernels** — Rejected as too heavy: Qi's
  ordering already comes from cadence + venue session; an event bus adds a
  message layer with no new capability here. The lesson taken from Nautilus
  is *determinism = fixed order*, which a linear pipeline preserves.
- **Strategy-declared reorderable topology** — Rejected: reordering is where
  parity dies (see proposal; the user ruled this out).

Rationale: fixed topology + replaceable *bodies* gives composition without
sacrificing determinism. The arrows carry parity; only the internals of a
node carry strategy choice.

### D2: Node = protocol with typed Input/Output, one `run` per node

Each node is a `Protocol` with a single `run(inputs) -> outputs` method and
dataclass frames:

- `ResolveSubsInput(strategy) -> ResolveSubsOutput(subscriptions)`
- `DetermineDueInput(subscriptions, now, venue, last_delivered) -> DetermineDueOutput(due_subscriptions)`
- `GateBySessionInput(due_subscriptions, now, venue) -> GateBySessionOutput(gated_subscriptions)`
- `ServeBarsInput(subscription, now, venue, buffers) -> ServeBarsOutput(events)`
- `ShapeEventsOutput` = `Events(closed_frames_by_symbol)` + `ReadOnlyPortfolio`
- `decide(events, portfolio) -> list[Order | ExitIntent]` (author returns typed items)
- `SubmitDecisionsInput(decisions, venue, now, cadence) -> SubmitDecisionsOutput(fills)`

`process_strategy` becomes: resolve defaults (or config-declared overrides),
then run each node's `run` in pinned order, threading typed outputs to the
next node's inputs. No node reads IO or wall-clocks; all state passes through
the input frames.

### D3: Replaceable bodies come from `strategy.config`, resolved once at construction

A strategy declares overrides as config fields (e.g. `scheduling: CustomSchedule`,
`data_adapters: [SentimentAdapter(...)]`). The engine resolves override →
node body at construction (same place `_resolve_subscriptions` already
exists), so:
- Config reload / invalidation replays the same resolution (spec
  `Signal cache and warm start` cache-invalidation contract).
- The node override is part of the deterministic input set, so replay
  reproduces it.
- Non-replaceable nodes (`GateBySession`) reject an override at resolution
  with a clear error (spec `Session gate authority is pinned`).

Alternative considered: strategy subclasses override a node method directly.
Rejected — a config field is declarative, survives reload, and keeps node
bodies framework-owned.

### D4: Compiled typing on the seam

- `StrategyProtocol.decide(events, portfolio) -> list[Order | ExitIntent]`
- `Events.bars(symbol)` returns `DataFrame` (empty frame for a non-advanced
  subscription) — never `None`; removes the `DataFrame | dict | None` union.
- `ExitIntent.position` is the typed `Position`; the engine builds exit
  orders from `position.instrument` with no `getattr(pos, ...)` fallback.
- `_portfolio_for_decision` always returns a constructed read-only view
  (default `starting_equity` when no portfolio wired); the `| None` drops.
- Node frames are dataclasses with no optional fields on the decision path.

Result: `decision_item` dispatch (`isinstance(item, Order) / isinstance(item,
ExitIntent)`) becomes exhaustive; the "unknown item" branch stays as a
telemetry-surfaced loud rejection (spec `Typed decision seam`).

### D5: Legacy teardown sweeps references, not rejection tests

The 3-method surface is already gone from `quant/src`; what remains is
stale *references* in docstrings/docstrings and tests that *assert rejection*
(which stay — they pin the new contract). Sweep `engine.py` docstring,
`strategies/base.py` docstring, `example_equity` header, `README.md`,
`docs/` for `calculate_indicators`/`generate_signals`/`manage_trade`
language; keep the rejection tests in `test_trader_core` /
`test_strategy_loader`.

## Risks / Trade-offs

- **[Topology frozen, but a future need for a real DAG appears]** → The
  typed node protocol is the seam: if a true DAG ever lands, nodes stay the
  same, only the runner changes. Mitigation is keeping node bodies
  order-agnostic (each `run` self-contained).
- **[Empty-frame for non-due subscription breaks authors who test `is None`]** →
  This is intended (spec); the migration is one line (`if bars is None` →
  `if bars.empty`). Keep the breaking change loud in tasks/docs.
- **[Config-declared overrides dilute the declarative surface]** → Respect
  `GateBySession` pinning: any override attempt there is a hard, tested
  rejection; overrides are additive fields, not new DSL.
- **[Byte-parity drift on goldens during refactor]** → Ship the refactor
  behind the existing two-process golden + parity tests; land in one commit
  so the goldens re-pin atomically, then run the full suite.

## Migration Plan

1. Extract node protocols + default bodies in `quant/core/nodes.py` (pure
   move of existing behavior — no behavioral change).
2. Re-point `process_strategy` at the runner; run goldens; the transcript
   MUST be byte-identical (it is built from the same inputs in the same
   order).
3. Add config override resolution (`DetermineDue`, `ServeBars` adapter) +
   `GateBySession` rejection.
4. Compile the typing (`decide` return, `Events.bars`, `ExitIntent`,
   portfolio) — the one breaking change is `Events.bars` empty-frame.
5. Legacy docstring sweep + docs update.
6. New node-contract tests (topology frozen, each replaceable seam
   deterministic, `GateBySession` non-replaceable, loud unknown-item
   rejection).
7. Rollback: this is a same-tree refactor; the old method body is the
   rollback, and goldens are the gate.

## Open Questions

None — the two decisions that could have changed the shape (topology
strictness, custom scheduling scope) were resolved with the user before
capture.
