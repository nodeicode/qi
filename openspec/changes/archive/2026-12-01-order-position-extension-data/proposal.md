# Proposal

## Why

A multi-leg or composite order (spread, condor, strangle) carries venue-defined
structure — leg definitions, net-price semantics, unit attribution — that the
standard single-instrument `Order`/`Position` cannot express without either a
strategy-authored wrapper (forbidden by the import layering: strategies are
terminal leaves and cannot import venue internals) or dispatch machinery in the
primitives. Execution already varies only at the venue: it decides how a
composite is filled (decomposed per leg, or collapsed into one synthetic
net-priced unit). What `Order`, `Fill`, and `Position` lack is a passive
add-on channel: venue-authored data that rides alongside the primitives through
every seam (schema round-trip, fills, snapshots, recovery) without any of it
being interpreted by the pinned pipeline logic.

## What Changes

- `Order` gains `addon_data: dict` — optional, JSON-serializable, default
  empty; carried verbatim by `to_schema`/`from_schema` so orders cross the
  backtest/live seam unchanged. Standard single-instrument execution never sets
  it; it is not required for parity.
- `Fill` and `Position` each gain `addon_data: dict` — the venue attaches
  attribution at fill reporting (a composite's leg breakdown in the collapse
  style, or unit grouping in the per-leg style); a position inherits its
  opening fill's `addon_data`. Snapshot/recovery and the PositionDict
  round-trip preserve it verbatim.
- **Ledger math is untouched**: portfolio aggregation, equity/PnL metrics, and
  the decision transcript never read `addon_data`; PnL is bit-identical with
  `addon_data` populated vs. empty. Conformance asserts this on both roots.
- The venue's execution client owns the **fill style** per venue+asset —
  decompose a composite into one fill per instrument, or collapse it into one
  fill on a synthetic key at a net price — and MUST keep that style identical in
  backtest and live (parity). A venue that introduces a synthetic key MUST
  resolve price lookups for that key through its own data source, or the
  position would be silently unpriced in portfolio metrics.
- No new counted primitive; no protocol/registry/dispatch machinery; no unit
  aggregation in the portfolio; no standardized leg-data contract — the add-on
  shape remains venue-defined, validated at the venue's submit seam.
- Not breaking: additive fields with defaults; existing schemas round-trip
  unchanged.

## Capabilities

### New Capabilities
<!-- none introduced — this reshapes existing order/position seams -->
- None.

### Modified Capabilities
- `execution`: the typed order primitive gains a passive add-on channel; the
  venue's execution client owns composite fill style (per-leg vs. synthetic
  collapse) per venue+asset, constant across backtest and live, with
  synthetic-key pricing resolved through the venue's data source.
- `portfolio`: fills and positions carry passive add-on data that round-trips
  (snapshot/recovery/PositionDict) verbatim and is never read by ledger math.

## Impact

- `quant/order.py` — `Order.addon_data` field + `to_schema`/`from_schema` keys;
  hash/eq note for the frozen dataclass.
- `quant/portfolio/base.py` — `Fill.addon_data`, `Position.addon_data`,
  `_snapshot`/`_from_snapshot`, `to_position_dict`/`from_position_dict` keys.
- `quant/portfolio/portfolio.py` — no change (verified to read only default
  keys).
- `quant/venue/backtest.py` + live execution client — fill-style seam
  documented and priced (no concrete composite shipped in this change).
- Tests: `quant/tests/test_order.py`, `quant/tests/test_portfolio.py`,
  `quant/tests/extensions/test_conformance_portfolio.py` + a venue conformance
  scenario; parity and two-process determinism guards stay green.
- Docs: `docs/primitives.md` and the agents docs note the add-on channel.
- No new runtime dependency.
