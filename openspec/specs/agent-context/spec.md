# Agent Context Specification

## Purpose

Layered markdown context for AI agents — because most extensibility work on quant-engine will be done by agents, the repo MUST ship a small set of authoritative, code-anchored context documents that give an agent the invariants, map, and recipes in one read, kept in sync with the code surface.

## Requirements

### Requirement: Root orientation contract

The repo MUST contain a root `AGENTS.md` that an agent can read first and, in under one screen, learn: what the repo is, the invariants that must never be broken (parity, adjusted bars, determinism), the command map (test/lint/format per module), and where to look for the deeper documents (this capability's per-subsystem docs, `docs/extensibility.md`, openspec). It MUST NOT duplicate subsystem detail — it points at it.

#### Scenario: Orientation in one read
GIVEN an agent that has only read root `AGENTS.md`
WHEN it is about to make its first edit
THEN it knows the repo's invariants, the test commands, and the exact document to read next for its subsystem

### Requirement: Per-subsystem agent docs

Each public subsystem (strategy authoring, decision engine, venue, data access, portfolio, observability, and the live host recipe) MUST have a dedicated agent-facing document under `agents/` that captures: what lives there (files), the local invariants and conventions (typing rules, state-machine rules, canonical timestamps), the extension points specific to it, and how to extend safely with a runnable example. Subsystem docs MUST be discoverable from root `AGENTS.md` by a stable index.

#### Scenario: Subsystem doc drives an extension
GIVEN an agent extending the venue subsystem (e.g. adding a venue backend)
WHEN it reads `agents/venue.md`
THEN it finds the protocol contract, the files involved, the invariants (e.g. naive-UTC boundary), and a runnable example to model the extension on

#### Scenario: Stable index from root
GIVEN a new capability is added
WHEN root `AGENTS.md` is read
THEN the new subsystem's agent doc is listed in the index

### Requirement: Extensibility recipes

`docs/extensibility.md` MUST contain executable recipes — add a strategy, add a data source, add a venue, add an executor, build on observability primitives — each with a working minimal example wired to the tests, not pseudocode. Every recipe MUST be verified to run against the installed SDK.

#### Scenario: Recipe runs as written
GIVEN a developer (or agent) following the "add a strategy" recipe
WHEN they copy it into a fresh checkout
THEN it runs and its test passes without modification

### Requirement: Reference concept documents (recipe vs contract)

The repo MUST document reference compositions — amalgamations of existing primitives, e.g. a dynamic universe, a rotation, or a hedge shape — as concept documents under `docs/concepts/`, in a recipe or contract flavor, and MUST maintain a counted-primitive index of the closed primitive set so an agent knows what is safe to change.

#### Scenario: Recipe concept assembled on demand
GIVEN a non-parity-sensitive composition described in a **recipe** concept (prose + worked example)
WHEN an agent follows it
THEN it builds on the existing primitives without adding a new primitive

#### Scenario: Contract concept enforces parity
GIVEN a parity-sensitive composition described in a **contract** concept (prose + runnable invariant check), e.g. a universe with listing/delisting
WHEN an agent's implementation follows it
THEN a runnable point-in-time check verifies the composition agrees across backtest and live (survivorship), so the guarantee is provable rather than asserted

#### Scenario: Counted-primitive index guides safety
GIVEN the counted index (venue, portfolio, position, instrument, observability, data, engine)
WHEN an agent reads it
THEN each primitive is tagged with its derivation and replaceability, so the agent sees at a glance what is safe to change and at what cost

### Requirement: Context-code sync

Per-subsystem docs MUST be kept coherent with the code: a change that adds/renames/removes a public extension point, protocol, or invariant MUST update the corresponding agent doc and the extensibility recipe in the same change. Every doc and agent-doc reference in this tree MUST resolve; review checks the links a change touches.

#### Scenario: Extension point change updates docs
GIVEN a change that renames an extension point in the venue subsystem
WHEN the change lands
THEN `agents/venue.md` (and any recipe referencing it) is updated in the same change

#### Scenario: A deleted document is not left linked
GIVEN a change that deletes or renames a subsystem document
WHEN review reads the touched docs
THEN every reference to it is updated or removed in the same change, so no
link in the tree points at a missing file

### Requirement: Baseline scope and growth

Version 1 MUST ship the root orientation contract, the per-subsystem docs for the v1 surface (strategy authoring, engine, venue, data access, portfolio, observability, live host), and the extensibility recipes. Refinement (deeper gotchas, worked examples from real strategies, migration notes) is continuous and MUST NOT block the launch baseline.

#### Scenario: Baseline complete at launch
GIVEN the public repo at launch
WHEN an agent reads `AGENTS.md` + `agents/*.md` + `docs/extensibility.md`
THEN every v1 subsystem is covered with invariants and at least the add-a-strategy recipe runs
