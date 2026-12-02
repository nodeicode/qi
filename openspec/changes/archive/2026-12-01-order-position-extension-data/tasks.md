# Tasks

**Commit contract (from the codebase convention):** each task is one commit or a
small coherent batch; each commit leaves `uv run test` + `uv run ruff check .`
green. Run through the repo's test runner (`uv run test`) as the gate.

## 1. Order add-on channel

- [x] 1.1 Add `addon_data: dict = field(default_factory=dict)` to the frozen
      `Order` in `quant/order.py` and carry it through `to_schema` /
      `from_schema` (`.get("addon_data", {})` so older schemas still parse).
      Include the payload in `__eq__` but exclude it from `__hash__` (the dict
      is unhashable; nothing on the decision path hashes an order). Verify
      `quant/tests/test_order.py` gains a case: an order with `addon_data`
      round-trips equal including the payload, and an order without it
      round-trips byte-identical to before; `uv run test -m unit` + `ruff`
      green.
- [x] 1.2 Verify add-on data never enters the decision transcript: assert an
      order with `addon_data` produces an identical transcript record to one
      without it (the two-process determinism fingerprint stays byte-stable).
      Verify the determinism tests
      (`quant/tests/backtest/test_determinism_two_process.py`) still pass.

## 2. Fill and Position add-on channel

- [x] 2.1 Add `addon_data: dict = field(default_factory=dict)` to the frozen
      `Fill` in `quant/portfolio/base.py`, and make `Position.__init__` copy
      the opening fill's `addon_data` onto `Position.addon_data`. Verify a fill
      → position inheritance test (position inherits the opening fill's
      payload) in `quant/tests/test_portfolio.py`.
- [x] 2.2 Extend `Position._snapshot`/`_from_snapshot` and
      `to_position_dict`/`from_position_dict` to round-trip `addon_data`
      verbatim, handled as its own key (not folded into the `_extras`
      preserve-verbatim path). Verify snapshot → recover → equal position
      including the payload, and the PositionDict round-trip preserves it.
- [x] 2.3 Prove the ledger is indifferent: in `quant/tests/test_portfolio.py`,
      verify two identical fill streams — one with `addon_data` populated, one
      empty — produce identical cash, equity, realized, and unrealized PnL via
      `Portfolio` (portfolio.py is unchanged).

## 3. Conformance and the venue fill-style seam

- [x] 3.1 Extend `quant/tests/extensions/test_conformance_portfolio.py` with
      two checks run against both roots: `addon_data` round-trips verbatim
      through position → snapshot → recovery → PositionDict, and the PnL
      identity (`equity - starting_equity == realized + unrealized`) is
      bit-identical with `addon_data` populated vs. empty. Verify both roots
      report `None` (pass); a version that fails the identity still fails
      loudly.
- [x] 3.2 Add a venue-level test (via the venue conformance or
      `test_order_venue_flow.py`) that a synthetic-keyed collapsed fill prices
      through the venue's data source (not silently skipped by
      `_resolve_prices`), and that per-leg and synthetic-collapse styles settle
      through one `Portfolio` with equal aggregate cash and PnL. Verify the
      venue conformance suite passes on both roots.

## 4. Docs sync

- [x] 4.1 Update `docs/primitives.md` and the relevant agents docs
      (`agents/execution.md`, `agents/portfolio.md`) to document the
      `addon_data` add-on channel and the venue-owned fill style (per-leg vs.
      synthetic collapse). Verify doc examples import cleanly and internal
      links resolve.

## 5. Integration verification

- [x] 5.1 Run the full suite (`uv run test`) plus `uv run ruff check .` and
      `uv run ty check`; verify green, the two-process determinism and parity
      tests unchanged, and `git diff` review confirms `portfolio.py`, the
      engine, and metrics never read `addon_data` (it reaches no ledger math or
      transcript).

## Workflow follow-up

The following steps run outside tracked task progress, after implementation
above is complete:

- `openspec validate` the change (no warnings/failures).
- Archive the change once its tasks are done (syncs deltas into the main
  `portfolio` / `execution` specs).
- Commit the implementation + docs (per the codebase commit convention, green
  between commits).
- Push and confirm the CI workflow end to end: `gh run view` shows the
  push/PR workflow (uv sync + `ruff` + the one test suite) green.