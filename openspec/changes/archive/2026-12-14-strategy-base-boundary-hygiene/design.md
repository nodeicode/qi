# Design

## D1 — Bans keep their effect, homes update

"quant submodule enforces internal layering bans" keeps the TID251 ban
mechanics and per-file exemptions, and re-anchors the protocol-type clause to
`quant.core.protocols` / `quant.utils.positions`; the engine re-export scenario
now states the module is gone.

## D2 — The `_utils` requirement updates its one stale scenario

"quant.core._utils stays private to core" keeps its relocation mandate and
repoints the IC-gate scenario to `quant.utils.options` (the executors tree no
longer exists).
