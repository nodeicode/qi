# Design — Orders-Only Decision Surface

## Context

See `proposal.md` — Why. The node-pipeline change (`engine-node-pipeline`,
archived) left the seam as `list[Order | ExitIntent]` with an engine-side
translation layer (`exit_to_order` / `_instrument_for` / `_exit_record` /
the `isinstance` dispatch in `SubmitDecisionsNode`, plus a duplicated
`_exit_to_order` method on both `TradingEngine` and the node). This change
collapses the union to `list[Order]` and deletes the translator, completing
the typing goal and making partial reduce a first-class expression.
Requirements live in the change's `specs/`.

## Goals / Non-Goals

Goals:
- `decide -> list[Order]`; delete `ExitIntent` and every translator
  function; `SubmitDecisionsNode` forwards items as-is.
- Partial reduce becomes expressible (author sizes the opposite-side order).
- The portfolio's existing fill-reconciliation (adjust/reduce/close/flip)
  is the single reconciler; no new ledger logic is introduced.

Non-Goals:
- Changing venue clients or the fill ledger (they already reconcile
  arbitrary orders).
- Supporting multi-cadence same-symbol subscriptions (rejected at
  construction in the node-pipeline change; out of scope here).

## Decisions

### D1: Exit = opposite-side Order, reason on `tag`

The author reads `portfolio.open_positions()` and, for each position to
reduce or close, returns `make_order(inst, Side.SELL if direction > 0 else
Side.BUY, qty_author_chooses, tag="max-hold"|"stop"|...)`. The engine
submits it verbatim. No quantity inference: the author is in charge, so a
partial reduce is trivially the same shape as a full close.

Alternatives considered:
- Keep `ExitIntent` and add a `qty` field — rejected: keeps the union and
  the translation layer alive for no benefit; the portfolio already
  reconciles arbitrary order quantities.
- Engine-side "reduce by fraction" helper — rejected: reintroduces
  engine-owned sizing, which the specs explicitly moved to the author.

Rationale: the ledger already does the work; the author merely expresses
the intent as the same type as everything else. One type, one submit path,
no branching.

### D2: SubmitDecisionsNode submits as-is

The node's loop becomes: for each item, if it is an `Order`, submit it; if
not, loud-reject + emit `decision_rejected` (telemetry kept from the
node-pipeline change). No `ExitIntent` branch, no `exit_to_order` call, no
`_instrument_for`. `DecideOutput`/`SubmitInput` become `list[Order]`.

Consequence:
- The duplicated `TradingEngine._exit_to_order` and
  `SubmitDecisionsNode._exit_to_order` both delete; only the shared
  `exit_to_order` body needed to be removed entirely (it had one caller
  each — the wrappers — which are gone).

### D3: Portfolio is the order book (unchanged code, newly named)

No new ledger code. `Portfolio.apply_fill` → `Position.apply` already
handles: same-direction adjust (weighted avg price), opposing reduce
(partial realized PnL), opposing full close (realized PnL + trade-log
entry), and overshoot flip (residual re-applied). The change documents and
tests this as the reconciliation contract so authors can rely on it.

## Risks / Trade-offs

- **[Author builds the wrong side/quantity]** → The position exposes
  `direction` and `qty`; the author reads them (same info the engine used
  to). The goldens and a new partial-reduce test pin the shapes.
- **[Existing author code returns ExitIntent]** → Breaking change by
  design: `ExitIntent` disappears; the migration is mechanical (one
  `make_order` call per exit), and the rejection-asserting tests from the
  node-pipeline change must be updated to assert `list[Order]`.
- **[Golden re-pin needed]** → The trade log, transcript, and metrics
  shapes are unchanged (an exit order fills exactly like the translated
  exit order did, with the same side/qty); the goldens should re-pin
  byte-identical. If any re-pin differs, the diff must be reviewed — the
  translated order's side/qty was already identical to what the author now
  builds.

## Migration Plan

1. Delete `ExitIntent` from `quant/strategies/base.py`; update
   `Strategy.decide` and `StrategyProtocol.decide` to `list[Order]`.
2. Delete `exit_to_order` / `_instrument_for` / `SubmitDecisionsNode._exit_to_order`
   / `TradingEngine._exit_to_order` from `nodes.py` / `engine.py`;
   simplify `SubmitDecisionsNode.run` to submit Orders as-is (keep the
   loud-reject + telemetry for non-Orders).
3. Update `example_equity` and `golden_fixtures` author bodies to build
   closing orders from `portfolio.open_positions()`.
4. Run goldens: expect byte-identical; review any diff.
5. Add the partial-reduce test (trim/close/overshoot scenarios from the
   specs) and update seam-type assertions in `test_node_topology.py`.
6. Docs sweep (`README.md`s, `extensibility.md`, agents) for `ExitIntent`.
7. Rollback: `ExitIntent` returns as a type; the translator is
   re-added — goldens are the gate.

## Open Questions

None — the shape was settled by the user (orders-only, portfolio as order
book) before capture.
