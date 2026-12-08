# Execution Specification

## Purpose

The execution seam: the one interface (`ExecutorProtocol`) both environments implement, so the engine never touches broker specifics. Backtest simulates fills per asset class; live places and tracks real orders; both expose the same scheduling and position surface, and both implement the same per-asset-class contract so adding an asset class means adding one executor pair.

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
with its `data_source` and `execution_client` (`quant/venue/base.py` +
`quant/venue/_registry.py`), and pass that venue to `process_strategy`.
Backtest resolves the backtest venue (deterministic fills); live resolves
the registered live venue (broker-bound). An unknown venue id MUST fail
construction loudly.

#### Scenario: Backtest resolves the backtest venue
GIVEN a strategy declaring `venue="backtest"`
WHEN the backtester constructs the run
THEN it resolves the backtest venue (deterministic simulated fills) and passes it to `process_strategy`

#### Scenario: Live resolves the registered live venue
GIVEN a strategy declaring a registered live venue id
WHEN the trader constructs the run
THEN it resolves that venue's execution client (broker-bound, gated) and passes it to `process_strategy`

#### Scenario: Unknown venue id rejected
GIVEN a strategy declaring a venue id that is not registered
WHEN the driver resolves it
THEN construction fails loudly with the available venue ids

### Requirement: Executor protocol contract

The engine-centric `ExecutorProtocol` surface (`should_run`, `data_end_dt`,
`get_precomputed_signal`, `enter`, `exit`, lifecycle hooks, `record_run`;
`quant/core/protocols.py`) MUST be deleted. Backtest and live MUST each
expose a venue execution client that accepts typed `Order`s and reports
fills; scheduling comes from the strategy's declared subscriptions; the
engine loop records the decision transcript.

#### Scenario: Engine decoupled from broker APIs
GIVEN engine decision code
WHEN it needs scheduling, positions, or orders
THEN it talks only to the venue (its execution client and data source) — never to a broker SDK directly

#### Scenario: Both environments implement the protocol
GIVEN the backtest venue and the live venue
WHEN the execution-client methods are enumerated
THEN both implement each one with environment-appropriate semantics over the typed-order contract

#### Scenario: Engine never sees an executor
GIVEN the reshaped `process_strategy`
WHEN a decision produces an order
THEN the engine submits it to the venue's execution client — no `ExecutorProtocol` exists on the path

### Requirement: Backtest fills

Backtest fills MUST be simulated inside the backtest venue's execution
client (`quant/venue/backtest.py`), reshaping the machinery from
`ExecutorRouter`/`EquityExecutor`/`BacktestExecContext`
(`quant/backtest/executors/*`): fills price on closed tradable bars, honor
entry/exit timing rules, are gated (entry window, direction, session), and
record into the run ledger from which the equity curve and performance
metrics (`Backtester.compute_equity_curve` /
`calculate_performance_metrics`) are computed. At end of run the backtest
venue MUST force-close any remaining open positions (replacing
`ExecutorRouter.force_close_remaining`).

#### Scenario: Fill prices in tradable space
GIVEN a backtest order for a signal bar
WHEN the fill is simulated
THEN it prices on the tradable close of the closed signal bar while the author body ran on adjusted bars

#### Scenario: Gated order not filled
GIVEN an order outside the gate (entry window, direction, or session)
WHEN submitted to the backtest venue
THEN no fill is simulated and the decision transcript records the rejection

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
identical transformed `process_strategy` path, interpret the same typed
events and orders, and share the same position schema. Where fills
legitimately differ (slippage, partial fills), the divergence MUST be
attributable to the venue's execution client, not to decisions, and
observable (reported) rather than silent.

#### Scenario: Divergence attributable to execution
GIVEN the same strategy in backtest and live
WHEN outcomes differ
THEN the difference is explainable by the venue's fill simulation vs real order flow, and the monitor (when enabled) can surface it as execution-side, not decision-side

#### Scenario: Only the venue differs
GIVEN the same strategy, config, and event stream
WHEN processed in backtest and live
THEN both drive the same body through the same entry point, and outcomes differ only by the venue's fills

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
the engine, portfolio, or decision transcript; standard single-instrument
execution never sets it.

#### Scenario: Addon data round-trips byte-identically
GIVEN an order carrying a venue-defined addon_data payload
WHEN it is serialized and deserialized through the canonical order schema
THEN the round-tripped order equals the original including the payload

#### Scenario: Default empty for standard single-instrument orders
GIVEN an order built for standard single-instrument execution
WHEN it is serialized and deserialized
THEN the order round-trips unchanged with an empty add-on channel, and the
decision transcript is identical with or without the payload

### Requirement: Venue-owned fill style for composite orders

The venue's execution client MUST own how a multi-leg or composite order is
filled per venue+asset: one fill per instrument (per-leg style), or one fill
on a synthetic key at a net price (collapse style), with the same style applied
in backtest and live. Fills may carry venue-defined addon_data; the choice MUST
NOT require portfolio or engine changes. A venue that introduces a synthetic
key MUST resolve its price lookups through its own data source.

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

#### Scenario: Synthetic keys price through the venue's data source
GIVEN a venue that collapsed an order onto a synthetic key
WHEN the portfolio prices that position from the pricing source
THEN the venue's data source resolves a mark for the synthetic key, and the
position is priced rather than silently skipped
