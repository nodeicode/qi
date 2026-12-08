# Tasks

> **Status: STASHED FOR LATER** — this change is planned, not being
> implemented now. Do not start these tasks until the node-pipeline work is
> merged/archived and this change is explicitly pulled out of the stash.

## 1. Delete the ExitIntent type and its translation layer

- [x] 1.1 Remove `ExitIntent` from `quant/src/quant/strategies/base.py`;
      update `Strategy.decide` and `StrategyProtocol.decide` to
      `list[Order]`; remove the now-unused `Position`/TYPE_CHECKING import
      if it becomes dead.
      Verify: `rg "ExitIntent" quant/src` returns nothing; `ty` shows 0 new
      production errors.
- [x] 1.2 Delete `exit_to_order` / `_instrument_for` /
      `SubmitDecisionsNode._exit_to_order` / `TradingEngine._exit_to_order`
      from `quant/core/nodes.py` / `quant/core/engine.py`; simplify
      `SubmitDecisionsNode.run` to submit every `Order` as-is and keep the
      loud-reject + `decision_rejected` telemetry for non-Order items.
      Verify: `rg "exit_to_order|_instrument_for|_exit_to_order"` returns
      nothing; the submit node has no `isinstance(item, ExitIntent)` branch.
- [x] 1.3 Type the seam: `DecideOutput.decisions`, `SubmitInput.decisions`,
      and the engine's local `decisions` all become `list[Order]`.
      Verify: `ty` resolves the seam with no `Order | ExitIntent` and no
      `Any` item types.

## 2. Author bodies build closing orders

- [x] 2.1 Rewrite `example_equity` and `golden_fixtures` manage passes to
      build opposite-side `Order`s sized from `portfolio.open_positions()`
      (side from `pos.direction`, qty chosen by the author, reason on
      `tag`).
      Verify: `uv run test` green; the golden/parity runs reproduce —
      expect byte-identical trades/transcript (the old translator built
      the same side/qty), and review any diff.
- [x] 2.2 Add the partial-reduce tests from the specs: trim (10 → 6),
      full close, and overshoot flip, all through the real fill
      reconciliation.
      Verify: the new tests exercise `Position.apply` reduce/close/flip
      paths and pass; a trim of 4 from 10 leaves 6 open with partial
      realized PnL.
- [x] 2.3 Update seam-type assertions in `test_node_topology.py` /
      `test_node_overrides.py` that reference `ExitIntent` or the union.
      Verify: the node tests assert `decide -> list[Order]` and the submit
      node forwards items verbatim; `rg "Order | ExitIntent"` in `quant/tests`
      returns nothing.
- [x] 2.4 Confirm the unknown-item rejection test still fails loudly for a
      non-Order item (legacy signal string) and still emits
      `decision_rejected` through the monitor hook.
      Verify: the telemetry test from the node-pipeline change passes
      unchanged in spirit.

## 3. Docs sweep

- [x] 3.1 Remove every `ExitIntent` / "exit intent" reference from
      `quant/src/quant/core/README.md`, `quant/src/quant/strategies/README.md`,
      `docs/extensibility.md`, `agents/decision-engine.md`,
      `agents/strategy-sdk.md`; describe exits as opposite-side Orders.
      Verify: `rg "ExitIntent|exit intent"` in `quant/src quant/tests docs
      agents` returns only the OpenSpec change/archive records; links
      resolve.
- [x] 3.2 Full gate: `uv run test`, `uv run ruff check .`,
      `uv run ruff format .`, `uv run ty check` all green; two-process
      determinism and golden-regression tests re-pinned byte-identical.
      Verify: CI-compatible local run of all four commands exits 0.
