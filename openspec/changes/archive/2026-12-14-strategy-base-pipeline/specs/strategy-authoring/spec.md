# Spec Delta

## REMOVED Requirements

### Requirement: Strategy declares node overrides

## MODIFIED Requirements

### Requirement: Declarative strategy surface

A strategy MUST subclass `quant.core.StrategyBase` and carry the declarative
surface: `name` (registry key / log prefix), `config: BaseStrategyConfig`
with declarative fields (`instruments`, `venue`), plus the two implemented
pieces of the one pipeline — `fetch` (an async generator, the data entry) and
`decide` (the author body). Construction MUST validate the surface: callable
`fetch` and `decide` (naming what is missing), a `BaseStrategyConfig`
instance, and a registered venue id. `Delivered(data, now, cadence)` is the
frame a decision consumes. The 3-method contracted
(`calculate_indicators`/`generate_signals`/`manage_trade`) and its signal
strings MUST NOT appear on this surface.

#### Scenario: Bar-driven strategy constructs and resolves
- **GIVEN** a strategy declaring an equity instrument and a venue, with
  `fetch` and `decide` implemented
- **WHEN** it is constructed
- **THEN** the declarations resolve against `quant/venue` and `decide` is
  callable over delivered frames

#### Scenario: Decision body runs over typed data
- **GIVEN** a delivered frame passed to the author body
- **WHEN** `decide` evaluates
- **THEN** it reads the delivered data (adjusted bars only) plus the injected
  `portfolio` and returns typed `Order`s — no exit-intent type, no
  signal-string protocol

#### Scenario: Decide evaluates existing positions for exits
- **GIVEN** the injected `portfolio` holding open positions for this strategy
- **WHEN** `decide` runs
- **THEN** it evaluates those positions (entry price, qty, exposure, holding
  time) over the delivered frame and may return opposite-side `Order`s sized
  at any fraction of the open quantity — the legacy `manage_trade` role is
  folded into `decide`

#### Scenario: Exit intent closes a position on manage-cadence data
- **GIVEN** an open position and its manage-cadence bars
- **WHEN** the author body returns an opposite-side `Order` to close or reduce
  it
- **THEN** the pipeline routes the order to the venue — no engine-side
  `evaluate_manage_exit`/`manage_trade` machinery and no exit-intent type are
  invoked

#### Scenario: Exit intent is gone from the surface
- **GIVEN** a strategy body written for the previous `ExitIntent` contract
- **WHEN** its `decide` is inspected
- **THEN** `ExitIntent` is absent from the strategy base — exits and reduces
  are `Order`s only

### Requirement: Typed author body return

The author body MUST return typed decision items: `decide(data, portfolio)`
returns `list[Order]`. Every `Order` is a typed `quant.order.Order` built
through `make_order` — an exit or reduce is an opposite-side `Order` at the
author-chosen quantity, never a separate exit type. Any other item type
returned by the body MUST be rejected for that frame — logged, never
submitted — and the frame stays deterministic.

#### Scenario: Exit intent carries a typed position
- **GIVEN** an open position in the injected portfolio
- **WHEN** the author body returns an exit for it
- **THEN** the returned order is an opposite-side typed `Order` sized from the
  typed `Position` — no bare dict or `Any`

#### Scenario: Unknown item type is loud and unsent
- **GIVEN** the author body returns an item that is not an `Order`
- **WHEN** the frame is dispatched
- **THEN** the item is logged, is not submitted to the venue, and the frame
  stays deterministic

#### Scenario: Decide return is fully typed
- **GIVEN** the author body evaluates a frame
- **WHEN** it returns decisions
- **THEN** every item is a typed `Order` — no untyped items on the seam

## ADDED Requirements

### Requirement: fetch is the strategy's data entry

`fetch(venue, *, stop=None, run_start=None)` MUST be an async generator that
reads data through the venue and yields one `Delivered` frame per decision:
it subscribes to what it wants via `venue.subscribe` and point-reads via
`venue.get_data`/`venue.get_quote`. The strategy MUST never reach into a data
handler directly and never poll a clock; producers own timing. `run_start`
bounds a backtest's delivery to the run window.

#### Scenario: Decisions are fetch-driven
- **GIVEN** a strategy whose `fetch` yields one frame per closed bar
- **WHEN** its `run` executes
- **THEN** `decide` is called exactly once per yielded frame and the records
  match the fetched frames in order
