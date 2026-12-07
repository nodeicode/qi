# Spec Delta

## ADDED Requirements

### Requirement: Strategy declares node overrides

A strategy MAY declare replacement bodies for replaceable pipeline nodes in
its config: a custom DetermineDue scheduling rule and a data adapter for
non-subscription feeds. Overrides MUST live on the strategy config so they
survive config reload and cache invalidation without mixing pre/post-change
state. A strategy MUST NOT declare an override for a non-replaceable node
such as the venue session gate; such a declaration MUST be rejected at
construction or load time.

#### Scenario: Custom schedule declared on config
GIVEN a strategy declaring a scheduling rule in its config
WHEN the engine processes a tick
THEN the custom rule body runs in place of the default DetermineDue body

#### Scenario: Adapter declared on config
GIVEN a strategy declaring a data adapter in its config
WHEN the pipeline reaches the author body
THEN the adapted non-subscription data is present in the typed events surface

#### Scenario: Non-replaceable override rejected
GIVEN a strategy declaring an override for the venue session gate
WHEN it is constructed or loaded
THEN the declaration is rejected with a clear error

### Requirement: Typed author body return

The author body MUST return typed decision items: `decide(events,
portfolio)` returns `list[Order | ExitIntent]`. An `ExitIntent` MUST carry
the typed `Position` read from the injected portfolio, never `Any`; order
items are typed `quant.order.Order` built through `make_order`. Any other
item type returned by the body MUST be rejected loudly for that tick —
logged and surfaced through telemetry — and MUST NOT be submitted.

#### Scenario: Exit intent carries a typed position
GIVEN an open position in the injected portfolio
WHEN the author body returns an exit intent for it
THEN the intent's position is the typed Position object, not a bare dict or `Any`

#### Scenario: Unknown item type is loud and unsent
GIVEN the author body returns an item that is neither an Order nor an ExitIntent
WHEN the tick is processed
THEN the item is logged and surfaced through telemetry, is not submitted to the venue, and the tick stays deterministic

#### Scenario: Decide return is fully typed
GIVEN the author body evaluates a tick
WHEN it returns decisions
THEN every item is a typed Order or an ExitIntent — no untyped items on the seam
