# Spec Delta

## MODIFIED Requirements

### Requirement: One deterministic decision entry point

All trading decisions MUST flow through `process_strategy(strategy, now,
venue)` — the `executor: ExecutorProtocol` parameter becomes the venue.
The reshaped loop is a typed, acyclic node pipeline in pinned order:
`ResolveSubscriptions` → `DetermineDue` → `GateBySession` → `ServeBars` →
`ShapeEvents` → author body `decide(events, portfolio)` →
`SubmitDecisions` → transcript. It resolves the declared subscriptions,
serves closed bars from `self._buffers` (backtest replay or live
`data_source`), drives the author body with (events, portfolio), submits
returned typed `Order`s to the venue's execution client, and appends the
transcript. Backtest and live MUST invoke the same transformed path — the
same node topology and the same default node bodies; the venue is the only
divergence.

#### Scenario: Backtest and live drive the same function
GIVEN a backtest run and a live run of the same strategy
WHEN each bar/tick is processed
THEN both invoke the same reshaped `process_strategy` path over the same typed event stream, and any divergence between simulated and live outcomes is attributable only to the venue

#### Scenario: Deterministic rerun
GIVEN the same strategy, declarations, and event stream
WHEN processed twice in different processes
THEN the recorded decision sequences (entries, exits, sizes, orders) are identical

## ADDED Requirements

### Requirement: Node pipeline with pinned topology

The engine's decision path MUST be decomposed into named nodes with typed
Input/Output contracts, executed in a fixed acyclic order
(ResolveSubscriptions, DetermineDue, GateBySession, ServeBars, ShapeEvents,
author body, SubmitDecisions, transcript). The topology — node order and
connections — MUST be pinned and identical in backtest and live. A strategy
MAY replace the body of a replaceable node; it MUST NOT reorder nodes, add
edges, or drop a node.

#### Scenario: Fixed topology in both venues
GIVEN a strategy run through the backtest venue and the live venue
WHEN the pipeline executes
THEN both traverse the same node order with the same connections

#### Scenario: Reordered topology is rejected
GIVEN a strategy that attempts to declare a reordered topology
WHEN it is constructed or loaded
THEN the declaration is rejected with a clear error

### Requirement: Custom scheduling node body

The DetermineDue node's body MUST be replaceable by a strategy-declared
scheduling rule. The rule is a pure function of (declared subscriptions,
now, venue calendar, last-delivered state) that decides which
subscriptions advanced on this tick, including uneven or non-calendar
schedules such as session-open plus fixed intraday marks. A custom rule
remains bar-driven: it MUST NOT fetch data, read wall-clock time, or run
ad-hoc clocks on the decision path.

#### Scenario: Uneven schedule drives the tick
GIVEN a strategy declaring a custom schedule of session-open plus 30-minute marks
WHEN the engine processes a tick at a scheduled mark
THEN the author body runs over the due subscriptions' closed bars only

#### Scenario: Custom rule replays identically
GIVEN the same strategy, calendar, and last-delivered state
WHEN the custom scheduling rule runs twice in different processes
THEN it yields the same due-subscription list

### Requirement: Non-subscription data adapter seam

A strategy MUST be able to contribute data that is not bar-subscription
shaped — a sentiment feed, economic calendar, or account snapshot — to the
typed events surface via an adapter node body. The adapter runs on the same
deterministic inputs as every node and MUST NOT read data outside those
inputs; backtest and live run the same adapter body.

#### Scenario: Adapter feeds the author body
GIVEN a strategy declaring an adapter for a non-subscription feed
WHEN the pipeline reaches the author body
THEN the adapted data is present in the typed events surface

#### Scenario: Adapter replays identically
GIVEN the same adapter inputs
WHEN the adapter runs twice in different processes
THEN it produces identical adapted events

### Requirement: Session gate authority is pinned

The venue-session gate (GateBySession) MUST NOT be strategy-replaceable.
The venue's session calendar (`is_open_at` / forced-close) gates intraday
decision runs and bounds exits regardless of any custom scheduling rule: a
strategy MUST NOT schedule around a closed market.

#### Scenario: Custom schedule cannot bypass a closed market
GIVEN a strategy with a custom scheduling rule and a tick when the venue is closed
WHEN the engine processes the tick
THEN the author body runs no new entries and exits remain bounded by the venue's forced-close

#### Scenario: Forced close still bounds exits
GIVEN the venue declares a forced close
WHEN any scheduling rule would run the body
THEN exits are still bounded by the venue's forced-close

### Requirement: Typed decision seam

The author-facing seam MUST be fully typed: `decide` returns
`list[Order | ExitIntent]` (never `Any`); `Events.bars(symbol)` MUST return
the closed-bar frame or an empty frame — never `None` — for a subscription
that closed no new bar; the injected portfolio is always constructed, never
`None`; node Input/Output contracts are typed dataclasses with no optional
values on the decision path.

#### Scenario: Non-advanced subscription yields an empty frame
GIVEN a strategy whose subscription closed no new bar on this tick
WHEN the author body reads `events.bars(symbol)`
THEN it receives an empty DataFrame, not `None`

#### Scenario: Portfolio is always present
GIVEN any decision tick
WHEN `decide` receives its arguments
THEN `portfolio` is a constructed read-only view, never `None`
