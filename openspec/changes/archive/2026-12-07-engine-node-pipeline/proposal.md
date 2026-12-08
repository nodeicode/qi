# Proposal

## Why

The reshaped `TradingEngine` (spec `decision-engine`) runs a correct,
deterministic pipeline — but its steps are inlined in one method body
(`process_strategy`). The decision seam is loosely typed (`decide ->
list[Any]`, `Events.bars() -> DataFrame | dict | None`,
`ExitIntent.position: Any`, portfolio `| None`, ~66 `None`-bearing lines in
`engine.py`), and extension — a strategy needing data that is not
subscription-shaped, or uneven/custom scheduling — requires hand-editing
`engine.py` itself. The engine is robust but rigid and hard to extend
through external means; every change to the file is manual and error-prone.

## What Changes

- **Decompose `process_strategy` into named, typed, acyclic pipeline nodes**
  in a pinned order shared byte-for-byte by backtest and live:
  `ResolveSubscriptions → DetermineDue → GateBySession → ServeBars →
  ShapeEvents → AuthorBody.decide → SubmitDecisions → Transcript`. The
  topology — the arrows — is frozen and identical in both environments
  (parity is the arrows).
- **Replaceable node bodies, never reordering.** A strategy may supply its
  own *body* for a listed node (declared on its config, so the override
  survives config-change invalidation and replay); it may never reorder
  nodes or add edges between pinned nodes. The default body for every node
  is today's exact behavior.
- **Two replacement seams** (the extension points this unlocks):
  - `DetermineDue` — **BREAKING-for-extensibility, additive**: a strategy
    declares uneven/custom scheduling logic as this node's body — a pure
    function of (declarations, now, venue calendar, last-delivered state),
    still bar-driven, no data fetches, no intra-body clocks (invariant
    "Bar-driven scheduling" holds for custom rules too).
  - `Adapt` — a strategy feeds non-subscription data (sentiment, calendar,
    account snapshots) through a typed adapter that shapes it into the
    `Events` surface, without touching any pinned node.
- **`GateBySession` stays pinned and non-replaceable.** The venue's session
  calendar (`is_open_at` / forced-close) keeps its closed-market authority
  and forced-close bounding of exits regardless of any custom scheduler —
  a strategy cannot schedule around a closed market.
- **Compile the seam typing** (the "very few or no optionals/`| None`"
  goal):
  - `StrategyProtocol.decide(events, portfolio) -> list[Order | ExitIntent]`
    — concrete element type, no `Any`
  - `Events.bars(symbol)` never returns `None` — a non-advanced
    subscription yields an empty frame; **BREAKING**: author code testing
    `is None` must switch to `.empty`
  - `ExitIntent.position: Position` (typed), `_portfolio_for_decision`
    always constructs a view (never `None`)
  - every node has typed `Input`/`Output` dataclasses; the ~66
    `None`/`getattr` fallbacks in the decision seam shrink to ~zero
- **Legacy teardown.** No concrete 3-method strategy
  (`calculate_indicators` / `generate_signals` / `manage_trade` authored
  classes) remains in `quant/src`; purge every lingering 3-method
  reference in docstrings, comments, and docs. Tests that *assert* legacy
  rejection (spec `strategy-sdk`) stay — they pin the new contract.

## Capabilities

### New Capabilities

None — this change reshapes an existing capability and extends an existing
author surface; no new durable system behavior boundary is introduced.

### Modified Capabilities

- `decision-engine`: requirements change — `process_strategy` internals
  become a typed, acyclic node pipeline with pinned topology; node bodies
  (including `DetermineDue` scheduling and the `Adapt` data seam) are
  strategy-replaceable; `GateBySession` is non-replaceable; the decision
  seam's typing is compiled (no `Any`/`None` on the author surface).
- `strategy-authoring`: requirements change — a strategy may declare
  replacement node bodies (custom scheduling rule, data adapter) in its
  config; `ExitIntent.position` becomes the typed `Position`; the author
  body's return is `list[Order | ExitIntent]`.

## Impact

- `quant/src/quant/core/engine.py` — decompose into nodes (behavior
  preserved; transcript unchanged in shape)
- `quant/src/quant/core/protocols.py` — typed `StrategyProtocol.decide`
- `quant/src/quant/strategies/base.py` — typed `ExitIntent`
- `quant/src/quant/order.py` / `quant/src/quant/portfolio/**` — typed
  surfaces consumed by the seam (read-only)
- New `quant/core/nodes.py` (or equivalent) — node contracts + default
  bodies + config-declared override resolution
- Tests: determinism goldens (`test_determinism_two_process.py`,
  `test_golden_regression.py`), parity proof
  (`test_all_primitives_parity.py`) re-pinned on the node pipeline, new
  node-contract tests (topology frozen, each replaceable seam
  deterministic, `GateBySession` non-replaceable), legacy-teardown sweep
  verified by `test_import_layering.py` + a no-3-method-in-src check
- Docs: `docs/extensibility.md` (add-a-data-adapter + custom-schedule
  recipes), `quant/src/quant/core/README.md` pipeline diagram
