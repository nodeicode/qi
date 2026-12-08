# Tasks

## 1. Node-core extraction (pure move, no behavior change)

- [x] 1.1 Add `quant/core/nodes.py` defining per-node dataclasses/frames
      (`NodeInput`/`NodeOutput` protocol, `Node` protocol with a single
      `run(inputs) -> outputs`), plus default bodies for
      `ResolveSubscriptions`, `DetermineDue`, `GateBySession`, `ServeBars`,
      `ShapeEvents`, `SubmitDecisions`, `Transcript` — each body a verbatim
      extraction of the corresponding inline logic from `process_strategy`.
      Verify: `quant/core/nodes.py` imports with no errors; every extracted
      default node body is exercised by the existing backtest/live unit
      tests before `process_strategy` is re-pointed.
- [x] 1.2 Re-point `TradingEngine.process_strategy` at the node runner —
      resolve defaults, run each node's `run` in the pinned order
      (ResolveSubscriptions → DetermineDue → GateBySession → ServeBars →
      ShapeEvents → decide → SubmitDecisions → Transcript), threading typed
      outputs to the next node's inputs.
      Verify: `uv run test -m backtest` green — in particular
      `test_determinism_two_process.py` and `test_golden_regression.py`
      reproduce the **same byte-identical transcript** (goldens re-pinned
      atomically in the same commit).
- [x] 1.3 Freeze the node topology as the single shared path: add a
      `NODE_ORDER` constant (or equivalent) that backtest and live both
      consume, and assert the existence of a single definition.
      Verify: a unit test reads `NODE_ORDER` and asserts it is exactly
      `[ResolveSubscriptions, DetermineDue, GateBySession, ServeBars,
      ShapeEvents, Decide, SubmitDecisions, Transcript]` — no reordering, no
      extra nodes, no dropped nodes.
- [x] 1.4 Assert topology pinning at construction: a strategy that attempts
      to declare a reordered/added-edge topology is rejected with a clear
      error.
      Verify: new test in `quant/tests/backtest/` constructs such a
      strategy/engine and asserts the rejection error message; `uv run test
      -m backtest` green.
- [x] 1.5 Remove the inlined step bodies from `process_strategy` so it only
      threads nodes (no duplicated logic remains alongside `nodes.py`).
      Verify: `rg` shows `process_strategy` contains no inlined
      `_serve_window`/`_due_subscriptions`/session-gate bodies — they live
      only in `nodes.py` default bodies; full backtest suite still green.

## 2. Replaceable seams: custom scheduling + data adapter

- [x] 2.1 Define the `DetermineDue` replacement contract: a strategy-declared
      scheduling rule is a pure function of `(subscriptions, now, venue
      calendar, last_delivered)` returning the due-subscription list; the
      default body is today's `closed_bar_asof` + `_last_delivered` logic.
      Verify: node-contract test drives the default body and a custom body
      over the same inputs and asserts both return `list[Subscription]`
      (never `None`), and that the custom body produces the same
      due-subscription list across two processes (deterministic replay).
- [x] 2.2 Wire config-declared overrides resolved at construction (per
      `_resolve_subscriptions` precedent): `strategy.config` fields such as
      `scheduling` select the `DetermineDue` body; `data_adapters` select
      adapter bodies at the `ServeBars`→`ShapeEvents` seam.
      Verify: an off-line live-path unit test declares a custom schedule
      (session-open + 30-min marks) and asserts the author body runs only at
      the scheduled marks over due subscriptions' closed bars; config change
      invalidates the resolved node body (re-resolution on reload).
- [x] 2.3 Implement the adapter seam: a strategy-adapter body receives the
      same deterministic node inputs and shapes non-subscription data
      (sentiment/calendar/account snapshot) into the typed `Events` surface
      the author body reads.
      Verify: adapter replays identically across two processes; backtest and
      live run the same adapter body; `Events.bars` still never returns
      `None` (empty frame for a non-advanced subscription).
- [x] 2.4 Enforce `GateBySession` pinning: any override attempt on the
      session-gate node is rejected at construction/load; the venue
      `is_open_at`/forced-close gating logic is untouched by custom
      schedulers.
      Verify: a test attempts a `GateBySession` override and asserts a clear
      rejection error; a custom scheduler cannot produce a decision run at a
      closed-market tick (venue closed ⇒ no new entries, forced-close
      bounds exits).

## 3. Compiled typing on the decision seam

- [x] 3.1 `StrategyProtocol.decide(events, portfolio) -> list[Order |
      ExitIntent]` (drop `list[Any]`); `ExitIntent.position` typed `Position`
      (from `quant/portfolio`), never `Any` — update usages in
      `determinism`/`base.py` and `example_equity`.
      Verify: `my` strict typing passes; a strategy body only returning typed
      `Order`/`ExitIntent` items (example_equity) satisfies the protocol at
      construction.
- [x] 3.2 `Events.bars(symbol)` returns `DataFrame | dict[str, DataFrame]`
      with an **empty frame** for a non-advanced subscription — never `None`;
      update the docstring and any author code that tested `is None`.
      Verify: node-contract/engine test asserts `bars("non-due-symbol").empty
      is True` and that no `None` can be returned; full suite plus goldens
      green after the (one-line) migration in any author code.
- [x] 3.3 `_portfolio_for_decision` always returns a constructed read-only
      view (default `starting_equity` when no portfolio wired); drop the
      `| None` union on the injected portfolio path; remove the
      `getattr(pos, ...)` fallbacks when building exit orders (use
      `position.instrument`).
      Verify: `my` strict typing passes; a decision tick without a wired
      portfolio receives a non-`None` read-only view; exit-intent tests pass.
- [x] 3.4 Tighten decision-item dispatch: `isinstance(item, Order)` /
      `isinstance(item, ExitIntent)` exhaustiveness with loud rejection of
      unknown items (logged + telemetry, never submitted) — spec `Typed
      decision seam`.
      Verify: new test returns an unknown item and asserts it is logged,
      surfaced via telemetry, not submitted, and the tick stays
      deterministic; transcript records it as `kind: other`.

## 4. Legacy-teardown sweep + docs

- [x] 4.1 Sweep every lingering 3-method
      (`calculate_indicators`/`generate_signals`/`manage_trade`) reference in
      `quant/src/quant/core/engine.py`, `quant/src/quant/strategies/base.py`,
      `example_equity/strategy.py` docstrings, `README.md`, and `docs/*.md` —
      rewrite to the declarative `decide` language; keep the rejection-
      asserting tests (`test_trader_core`/`test_strategy_loader`/ext
      `test_strategy_sdk_example`).
      Verify: `rg "calculate_indicators|generate_signals|manage_trade"`
      returns only the rejection tests (and the strategy-sdk/authoring specs
      that pin rejection); `uv run test` green.
- [x] 4.2 Update `docs/extensibility.md` with the add-a-custom-schedule and
      add-a-data-adapter recipes (config-declared node bodies); update
      `quant/src/quant/core/README.md` pipeline diagram to the node pipeline.
      Verify: markdown links from `README.md`/`docs/` resolve (existing
      resolve-check in CI passes).
- [x] 4.3 Full-suite + typing gate: `uv run test`, `uv run ruff check .`,
      `uv run ruff format .`, `uv run ty check` all green on `main`, with the
      two-process determinism and golden-regression tests re-pinned.
      Verify: CI-compatible local run of all four commands exits 0.
