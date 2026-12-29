# Primitives — the counted index

Qi exposes a **closed, counted set of 8 primitives**. It is an editorial
reduction, not a vocabulary: membership is derived by test, not taste, and
numbering is for counting/indexing, never ranking.

**Derivation** (why a thing is a primitive):

- **parity-load-bearing** — if backtest and live disagree here, results lie
  (engine decisions, position, portfolio, instrument, venue identity,
  adjusted-bar / interval semantics);
- **universal-seam** — every strategy touches this regardless of venue/asset
  (data, execution, config, observability).

**Tier** (replaceability — decided by how Qi is used):

- **pinned** — the spine: engine decisions, portfolio/position accounting,
  instrument-ontology root rules;
- **port** — replaceable behind conformance: venue, data handler, executor,
  instrument type.

## The closed 8

| # | Primitive | Home | Derivation | Tier |
|---|---|---|---|---|
| 1 | venue | `quant.venue` | parity-load-bearing | port |
| 2 | portfolio | `quant.portfolio` | parity-load-bearing | pinned |
| 3 | position | `quant.portfolio` | parity-load-bearing | pinned |
| 4 | instrument | `quant.instruments` | parity-load-bearing | port (type) / pinned (ontology root) |
| 5 | observability | `quant.observability` | universal-seam | port (emitter) / pinned (span-key set) |
| 6 | config | `quant.config` | universal-seam | port |
| 7 | data | `quant.data` (concrete handlers) | universal-seam | port |
| 8 | engine | `quant.core.strategy` | parity-load-bearing | pinned |

## What is deliberately NOT a primitive

Anything narrow, non-universal, or alpha-specific: caches, clocks, message
buses, risk engines, and the strategy itself are implementation details or
alpha-owned, not primitives. A composed convenience (a universe, a rotation, a
hedge shape) is a **concept**, not a 9th primitive — see `docs/concepts/`.

## Why it matters

The set is the contract surface for the extension model (`docs/
extensibility.md`): **pinned** members are where parity lives and are the least
replaceable; **port** members are replaced behind per-port conformance suites
(`quant/tests/extensions/test_conformance_*.py`), which run against both the
backtest and live roots. A replacement that passes its port's suite in both
roots is parity-safe; one that does not must not paper/live a run.

This index is mirrored in root `AGENTS.md`; keep the two in sync when the set
changes (membership is derived by test, so a change starts there).

## What the data primitive is

`quant.data` is the read every strategy makes: a handler exposes
`get_data(instrument, kind, cadence, start, end)` and the `kinds` it answers,
and returns the canonical `BARS_COLUMNS` frame trimmed to closed bars. There is
no protocol to conform to — a replacement is any concrete object with that read,
held by the strategy that reads it (see `agents/data-access.md`).

## Add-on channel on the traded primitives

`Order`, `Fill`, and `Position` each carry an optional `addon_data` dict
(JSON-serializable, defaulting to empty) as a passive, venue-authored channel
for composite structure (leg lists, net-price semantics, unit attribution). It
round-trips unchanged through every seam — order schema, fills, position
snapshots, recovery, PositionDict — and is **never read** by the pinned
decision/portfolio math: PnL is identical with it populated or empty. Standard
single-instrument execution never sets it; the venue validates any structure it
interprets at its fill-reporting boundary.