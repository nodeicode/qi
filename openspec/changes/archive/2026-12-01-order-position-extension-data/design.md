# Design

## Context

See proposal.md — Why. The primitives are the one boundary a strategy (a
terminal leaf under `quant/tests/test_import_layering.py`) and a venue share;
today `Order` (`quant/order.py`) and `Position`/`Fill` (`quant/portfolio/base.py`)
carry no channel for venue-defined composite structure, and the import layering
forbids a strategy importing venue internals or the engine special-casing
concrete types. The portfolio ledger (`quant/portfolio/portfolio.py`) is pure
over a closed set of default keys — verified against its read surface: `state`,
`signed_qty`-derived accounting, `cost_basis`, `strategy`, `realized_pnl`,
`market_value(p)`, `unrealized_pnl(p)`, `_snapshot()`/`_from_snapshot()`, and
`Fill`'s `key`/`delta`/`price`/`strategy`. It never consults an attribute bag,
so a passive channel cannot disturb it.

## Goals / Non-Goals

**Goals:**
- A passive, JSON-serializable `addon_data` dict on `Order`, `Fill`, and
  `Position` that crosses every seam sealed (schema round-trip, fills,
  snapshot/recovery, PositionDict) and is never read by pipeline math.
- Both composite fill styles (per-leg decomposition and synthetic collapse)
  settle correctly through the *unchanged* ledger; the venue owns the choice.
- Conformance proves the two core properties on both roots: add-on data
  round-trips verbatim, and PnL is bit-identical with it populated vs. empty.

**Non-Goals:**
- No unit/group aggregation, no `PositionProtocol`, no subtype registry or
  dispatch machinery in the primitives.
- No standardized leg-data contract and no concrete composite (spread/condor)
  shipped — the add-on shape stays venue-defined.
- No change to the decision transcript or the determinism/parity fingerprint
  surface (transcript is unchanged, so add-on data cannot enter them).

## Decisions

**D1 — `addon_data` is a passive field on Order, Fill, and Position; nothing on
the decision path reads it.** `Order.addon_data: dict = {}` (frozen dataclass,
`default_factory=dict`); the venue attaches it when it reports a fill
(`Fill.addon_data: dict = {}`, also frozen), and the `Position` created from a
fill copies the opening fill's dict into `Position.addon_data`. The portfolio
aggregation, equity/PnL metrics, engine routing, and decision transcript never
touch it — guaranteeing by construction that research numbers cannot depend on
it. This is what makes "both fill styles" free: collapse vs. per-leg is purely
a venue fill-reporting decision expressed in the fills it emits, which the
ledger already consumes generically.
- Alternative rejected: a typed venue-owned subtype/protocol (the prior
  `venue-owned-order-and-position` direction). It adds registry/dispatch and a
  conformance surface that a passive dict does not need, and it requires
  primitives to interpret venue types. Rejected for this change's goal of
  minimal, passive extension.

**D2 — Round-trip seam mechanics keep add-on data verbatim without a schema
migration.** `Order.to_schema` gains an `"addon_data"` key and `from_schema`
reads `.get("addon_data", {})` (existing .get-based parsing is already
tolerant of new keys, so prior orders round-trip unchanged). For `Position`,
`_snapshot()`/`_from_snapshot()` gain an `"addon_data"` key, and
`to_position_dict`/`from_position_dict` round-trip it explicitly — excluded
from the `_extras` preserve-verbatim mechanism (`_CANONICAL_MANAGED_KEYS`
recomputes lifecycle keys; add-on data is neither recomputed nor an "extra",
so it is handled as its own key). The JSON-serializable constraint holds
because the canonical schemas already produce JSON-able dicts; `addon_data`
must itself be JSON-serializable or round-trip/recovery silently drop it, which
tests enforce.
- Note on the frozen dataclasses: `Order`/`Fill` derive `__hash__` from their
  fields, and a dict field is unhashable. Nothing on the decision path hashes
  an `Order`/`Fill` today; to stay safe `addon_data` is included in `__eq__`
  (round-trip equality must see it) but excluded from `__hash__`.

**D3 — The venue owns the fill style; collapse requires the venue to resolve
synthetic marks.** No execution-client signature changes. Per venue+asset the
venue's backtest and live clients must report a composite the same way: per-leg
fills on real instrument keys, or one collapsed fill on a synthetic key at a
net price. Collapse is only sound for portfolio math if the synthetic key has a
mark; `Portfolio._resolve_prices` already silently skips keys absent from the
pricing source, so a venue that introduces a synthetic key must resolve it
through its own `data_source` (or a pricing path that feeds the same key), or
the position would be understated. This change ships the contract and tests,
not a concrete composite fill simulator.
- Alternative rejected: let the portfolio aggregate multi-leg units (e.g. a
  `unit_id` ledger). That is machinery the ledger does not need for correctness
  — per-leg PnL sums to unit PnL by linearity — and it was the over-engineering
  this change is removing.

**D4 — Conformance and parity prove the two properties end to end.**
`quant/tests/extensions/test_conformance_portfolio.py` gains two checks run
against both roots: fills `addon_data` round-trips verbatim through
position → snapshot → recovery → PositionDict, and the PnL identity
(`equity - starting_equity == realized + unrealized`) is bit-identical for a
fill stream with `addon_data` populated vs. empty. A venue conformance scenario
prices a synthetic-keyed position through the venue data source. Existing
two-process determinism and golden parity guards stay green unchanged, because
the transcript/ledger fields they fingerprint do not include add-on data.

## Risks / Trade-offs

- [Frozen `Order`/`Fill` become unhashable once `addon_data` is non-empty] →
  exclude `addon_data` from `__hash__` (keep it in `__eq__`); nothing on the
  decision path hashes orders today, and a test asserts equality round-trip.
- [`addon_data` smuggles wall-clock/random content] → it cannot affect parity,
  the two-process fingerprint, or the transcript (all unchanged and add-on
  agnostic); it is attribution only, so non-determinism there is inert to the
  pipeline.
- [A collapse-style venue forgets to resolve its synthetic mark → silent
  understatement] → the venue-based conformance scenario prices the synthetic
  key through the venue's data source and fails if it is skipped.
- [Scope creep toward shipping a real composite] → non-goal; the tests
  fabricate per-leg and synthetic-collapse fills directly to prove ledger
  indifference.

## Migration Plan

All additive; no data migration. `Order.to_schema`/`from_schema` accept the new
key and older schemas (without it) still parse. Each commit adds a field +
round-trip test and leaves `uv run test` + `ruff` green, so the change is
reversion-safe up to any commit:

1. `Order.addon_data` + schema keys + round-trip test.
2. `Fill.addon_data`, `Position.addon_data` (inherit from opening fill) +
   snapshot/recovery + PositionDict round-trip tests.
3. Conformance additions (round-trip verbatim; PnL identity with vs. without)
   on both roots, plus the synthetic-mark venue scenario.
4. Docs sync (`docs/primitives.md`, agents docs) noting the add-on channel.

## Open Questions

- Whether the public name should be `addon_data` vs. an existing
  positional/`extras` label (settled as `addon_data` for this change); whether a
  future consumer wants add-on data surfaced in observability labels is out of
  scope and can be decided later without touching specs or tasks.