# Proposal

## Why

`strategy-authoring`'s canonical worked example still spells out the 
`DeclarativeStrategy`/`events.bars`/`ExitIntent`/`DecisionItem` surface — the
exact shape the strategy-driven rewrite deleted.

## What changes

The requirement keeps its name, its three scenarios, and its normative framing
(the shipped reference the golden/parity tests pin), and its code block is
replaced with the shipped `StrategyBase` surface: `fetch` over the venue plus
`decide(data, portfolio)` returning typed `Order`s (opposite-side for exits).

## Notes

Wording + snippet only; no behavior change.
