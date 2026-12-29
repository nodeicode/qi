# Execution Specification

## Purpose

The execution seam: the venue's execution client — the one `submit(order)`
interface both environments implement — so the pipeline never touches broker
specifics. Backtest simulates fills; live places and tracks real orders; both
share the same typed-`Order` surface, so the pipeline is identical and only the
fill source differs at the venue.

## Requirements

### Requirement: Typed order primitive

`quant/order.py` MUST define a typed `Order` carrying side, quantity, the
instrument, the venue, price context (limit/tag, price), and timestamps, with
canonical `to_schema`/`from_schema` round-tripping so orders cross the
backtest/live seam byte-identically.

#### Scenario: Order round-trips through the canonical schema
GIVEN a typed `Order` constructed for a strategy
WHEN it is serialized and deserialized
THEN the round-tripped order equals the original, and the venue/portfolio seams accept the canonical shape

### Requirement: Venue resolved from the strategy declaration

The driver (backtester on the backtest root; trader on the live root) MUST
resolve `config.venue` (a registered venue id) to a `Venue` instance wired
with its `execution_client` and its account access (`quant/venue/base.py` +
`quant/venue/_registry.py`), and hand it to `StrategyBase.run(venue)`.
Backtest resolves the backtest venue (deterministic fills); live resolves the
registered live venue (broker-bound). The venue serves no data: the driver
injects the data handler the strategy reads. An unknown venue id MUST fail
construction loudly.

#### Scenario: Backtest resolves the backtest venue
- **GIVEN** a strategy declaring `venue="backtest"`
- **WHEN** the backtester constructs the run
- **THEN** it resolves the backtest venue (deterministic simulated fills) and
  drives `StrategyBase.run` with it

#### Scenario: Live resolves the registered live venue
- **GIVEN** a strategy declaring a registered live venue id
- **WHEN** the trader constructs the run
- **THEN** it resolves that venue's execution client (broker-bound, gated) and
  drives `StrategyBase.run` with the venue

#### Scenario: Unknown venue id rejected
- **GIVEN** a strategy declaring a venue id that is not registered
- **WHEN** the driver resolves it
- **THEN** construction fails loudly with the available venue ids

### Requirement: Execution-client contract

Orders MUST flow through the venue's execution client: `StrategyBase._submit`
routes every returned typed `Order` to `venue.execution_client.submit(order,
*, now=..., cadence=...)`, forwarding the delivery instant and cadence so the
venue can clock and price the fill — the fill clock and the fill price are
both venue-owned in backtest and live. A venue without an execution client MUST report `None`
(logged, never silently recorded as a fill). The backtest client simulates
fills; the live client routes actual orders — the two differ only at this
seam; the pipeline is decoupled from broker APIs.

#### Scenario: Engine decoupled from broker APIs
- **GIVEN** a strategy run through a venue
- **WHEN** orders are submitted
- **THEN** the pipeline only ever talks to `venue.execution_client` — no
  broker SDK type is held by the pipeline

#### Scenario: Both environments implement the protocol
- **GIVEN** a backtest execution client and a live execution client
- **WHEN** each submits the same typed order
- **THEN** both accept the same `Order` shape over `submit`, and only the fill
  source (simulated vs broker) differs

#### Scenario: Engine never sees an executor
- **GIVEN** a dispatched frame with returned orders
- **WHEN** the pipeline submits them
- **THEN** each order reaches the venue's execution client with the frame's
  now/cadence, and the reported fill (or `None`) lands on the decision record

### Requirement: Backtest fills

Backtest fills MUST be simulated inside the backtest venue's execution
client (`quant/venue/backtest.py`), the single backtest fill engine:
fills are priced from the market at the fill instant (see *Fills are priced
from the market at the fill instant*), honor entry/exit timing rules, are
gated (entry window, direction, session), and record into the run ledger
from which the equity curve and performance metrics
(`Backtester.compute_equity_curve` / `calculate_performance_metrics`) are
computed. At end of run the backtest venue MUST force-close any remaining
open positions.

#### Scenario: Fill prices in tradable space
- **GIVEN** a backtest order for a signal bar
- **WHEN** the fill is simulated
- **THEN** it prices in tradable space (the injected market tape, else the
  tradable bar price) while the author body ran on adjusted bars

#### Scenario: Gated order not filled
- **GIVEN** an order outside the gate (entry window, direction, or session)
- **WHEN** submitted to the backtest venue
- **THEN** no fill is simulated and the decision record reports the rejection

### Requirement: Fills are priced from the market at the fill instant

A fill MUST be priced from the market price available at the fill instant,
resolved by the execution client's own pricing seam. A bar is the adjusted
series a strategy analyses, not an offer, so bars MUST NOT be the pricing
surface and the data layer MUST NOT grow one for it: the backtest client takes
the price from a host-injected `price_at(instrument, at, side)` tape (the price
the market offered at/after the fill clock, per side), and live needs no
equivalent because the broker's fill already is that quote. Bar pricing is only
a logged approximation, used when no tape was injected or the tape has nothing
at the fill instant: daily-or-longer cadences take the fill session's `Open`
(the fill clock is that session's open, so the open is its first tradable
price), moving the fill forward to the next bar that exists — logged — when the
session has no bar; intraday cadences take the bar at/after the clock at its
tradable close. Either path keeps the existing per-side slippage and
limit-crossing rules. A fill neither path can price MUST NOT be dropped
silently: it is refused with a warning naming the order, the fill clock, the
cadence, whether a tape was injected, and the last bar the run holds. The
client MUST log once, at INFO, which pricing path its run uses.

#### Scenario: Fill priced at the fill instant
- **GIVEN** a backtest order submitted with its frame's decision instant
- **WHEN** the execution client prices the fill
- **THEN** the price is the market price the injected tape reports at the fill
  clock, with per-side slippage and the limit-crossing rule applied on top

#### Scenario: Bar pricing is an announced approximation
- **GIVEN** a run with no injected price tape
- **WHEN** the client prices a daily fill
- **THEN** it uses that fill session's open, and the run's log names the
  bar-approximation path

#### Scenario: Unpriceable fill refused loudly
- **GIVEN** a fill whose market price neither the tape nor the bars resolve
- **WHEN** the client prices it
- **THEN** no fill is reported and a warning names the order, the fill clock,
  the cadence, the tape state, and the last bar the run holds

### Requirement: Live orders through venue-bound clients

The live path MUST reshape `LiveExecutor`/`UnifiedExecutor`
(`quant/live/executors/*`) and the `trader.py` loop into the live venue's
execution client: order submission is gated (venue session state + strategy
gates), fills and partial fills are tracked into the position schema, and
failures surface as errors rather than silent no-ops. No strategy talks to a
broker client directly.

The live venue's execution client MUST OWN the reconciliation of a submitted
order's outcome from the broker's async order surface (status, filled
quantity, average price) into a `FillReport`, including partial fills and
offline-stub fallback. The live loop MUST NOT define or inject broker-order
parsing; it only routes the execution client's reported fill back into the
portfolio.

#### Scenario: Gated submission
GIVEN a typed order from the author body
WHEN the live venue client is about to submit
THEN it verifies gates (e.g. market open, entry window) before placing the order

#### Scenario: Partial fill tracked
GIVEN a live order that fills partially
WHEN the venue client reconciles
THEN remaining quantity and status are tracked and reported in the position schema, and the Portfolio the strategy reads reflects the fill

#### Scenario: Partial fill reconciled by the execution client
GIVEN a live order that reports `filled_qty` less than `qty` from the broker
WHEN the execution client reconciles the submitted order
THEN it reports the partial fill (filled quantity, remaining quantity, average
price) via the same `FillReport` shape the engine and portfolio consume

#### Scenario: Offline client falls back to a full fill
GIVEN a stub/offline broker client with no usable order-status string
WHEN the execution client reconciles the submitted order
THEN it reports a full fill at the resolved price rather than inventing a
partial-fill split

#### Scenario: Live loop carries no broker parsing
GIVEN a trading run
WHEN the live loop submits an order and receives its fill
THEN the loop never inspects raw broker fields (`qty`, `filled_qty`,
`filled_avg_price`) — reconciliation is the execution client's job

### Requirement: Parity contract

Backtest and live MUST agree on decision-relevant semantics: both run the
identical `StrategyBase.run` over the same delivered frame stream, interpret
the same typed events and orders, and share the same position schema. Where
fills legitimately differ (slippage, partial fills), the divergence MUST be
attributable to the venue's execution client, not to decisions, and
observable (reported) rather than silent.

#### Scenario: Divergence attributable to execution
- **GIVEN** a divergence between backtest and live outcomes
- **WHEN** the parity test diagnoses it
- **THEN** the divergence is attributed to the execution client's fills, not
  to `StrategyBase.run`

#### Scenario: Only the venue differs
- **GIVEN** the same strategy driven by both venues
- **WHEN** decisions are compared
- **THEN** the decision records are identical up to the fills the venues price
  differently, and the pipeline path itself differs nowhere else

### Requirement: Executor conformance for custom implementations

Conformance MUST move to the venue seam: a custom venue's execution client is
only parity-safe if it passes the execution-port suite against both the
backtest and live roots (typed-order contract, fill-ledger invariants,
position surface). Qi's shipped venues pass by construction; a replacement
that does not pass MUST NOT be treated as trustworthy for paper/live.

#### Scenario: Conforming custom executor accepted
GIVEN a custom venue execution client that honors the typed-order contract
WHEN its conformance suite runs against both roots
THEN it passes and may run a strategy across backtest and live

#### Scenario: Contract-violating executor fails loudly
GIVEN a custom venue execution client that slips scheduling or fill semantics
WHEN its conformance suite runs
THEN it fails loudly rather than silently risking drift between research and production

### Requirement: Orders carry a passive add-on channel

`Order` MUST carry an optional `addon_data` dictionary (JSON-serializable,
defaulting to empty) as a passive channel for venue-defined structure (e.g.
composite leg definitions, net-price semantics). The contents MUST round-trip
verbatim through the canonical order schema, and MUST NOT be interpreted by
the pipeline, portfolio, or the deterministic decision record; standard
single-instrument execution never sets it.

#### Scenario: Addon data round-trips byte-identically
- **GIVEN** an order carrying a venue-defined addon_data payload
- **WHEN** it is serialized and deserialized through the canonical order
  schema
- **THEN** the round-tripped order equals the original including the payload

#### Scenario: Default empty for standard single-instrument orders
- **GIVEN** an order built for standard single-instrument execution
- **WHEN** it is serialized and deserialized
- **THEN** the order round-trips unchanged with an empty add-on channel, and
  the decision record is identical with or without the payload

### Requirement: Venue-owned fill style for composite orders

The venue's execution client MUST own how a multi-leg or composite order is
filled per venue+asset: one fill per instrument (per-leg style), or one fill
on a synthetic key at a net price (collapse style), with the same style applied
in backtest and live. Fills may carry venue-defined addon_data; the choice MUST
NOT require portfolio or engine changes. A venue that introduces a synthetic
key MUST resolve its price lookups through a concrete data handler; a venue
itself holds no data.

#### Scenario: Both fill styles settle in the common ledger
GIVEN a composite order filled per-leg and the same order collapsed to one
synthetic-net fill
WHEN both fill the same strategy portfolio
THEN the ledger books either style with equal aggregate cash and PnL, with no
engine or portfolio change

#### Scenario: Style is constant across environments
GIVEN a venue with a backtest and a live execution client for the same asset
WHEN each reports fills for the same composite order
THEN both report the same fill style (per-leg or collapsed), differing only in
fill prices

#### Scenario: Synthetic keys price through an injected handler
GIVEN a venue that collapsed an order onto a synthetic key
WHEN the portfolio prices that position from the pricing source
THEN the injected data handler resolves a mark for the synthetic key, and the
position is priced rather than silently skipped
