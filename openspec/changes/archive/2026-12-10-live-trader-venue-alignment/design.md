# Design

## Context

`UnifiedTrader` currently holds a single `AlpacaDataHandler`, `MarketSchedule`,
`AlpacaVenue`, and `Portfolio`, wires every `TradingEngine` to those
singletons (including injecting `engine.portfolio` and `engine.data_handler`),
and maintains a parallel `active_positions` mirror. The primitives already
express more than the trader uses: the engine takes `data_handler=None` →
falls back to `venue.data_source` and gates on `venue.allows_entry_at`;
`AlpacaVenue`+`AlpacaCalendar` resolve sessions; `ShapeEvents` reads whatever
portfolio is supplied (nodes.py:470 `ShapeEventsInput.portfolio`);
`AlpacaDataHandler.get_data` implements `DataSourceProtocol`. The missing
pieces are broker **auth**, and the venue **account/portfolio access** that
derives a Qi `Portfolio` from real account state so the engine does not take a
portfolio input at all. See proposal.md - Why and the `live-trading`, `venue`,
`decision-engine` specs.

## Goals / Non-Goals

**Goals**
- Make the `Venue` the self-contained live execution context: auth + data
  sourcing + account/portfolio access + ordering + session, so a strategy, the
  engine, and the trader address only the venue.
- Remove the portfolio (and data handler) from engine inputs: the engine
  derives them from the venue each tick.
- Make `UnifiedTrader` a thin orchestrator over one venue per declared venue
  id; no trader-held broker objects, data handlers, wallets, or session
  trackers; the broker account is the source of truth for live state.
- Keep the single-venue Alpaca paper deployment's observable behavior
  identical (`UnifiedTrader().run()`).
- Add direct tests for the resolver, venue account-access reconstruction,
  engine-no-portfolio-input, per-venue data sourcing, session gate, and import
  placement.

**Non-Goals** (see proposal - Impact / Out of scope)
- Asset-class expansion; engine/venue pipeline topology changes beyond sourcing
  account/data from the venue; scheduler redesign.

## Decisions

### D1 — The venue, not a new runtime, owns the context

Reject the earlier `VenueRuntime` composition idea. The `Venue` primitive is
already the single unit a strategy trades through (`id`, `data_source`,
`execution_client`, session); this change finishes it by adding broker auth
and account/portfolio access. No new concept, no 9th primitive.

### D2 — `AlpacaVenue` owns auth, data, account access, and ordering

`AlpacaVenue` becomes a factory-wired, self-contained live venue. It:

- **auth**: owns `clients: dict[str, TradingClient]`. The `_BROKER_CLIENT_DEFS`
  construction inside `AlpacaDataHandler` moves to a shared helper
  (`quant.venue.alpaca.build_alpaca_clients()`) reading the same env vars, so
  the data handler no longer owns trading accounts.
- **data sourcing**: owns `data_source` (the now data-only `AlpacaDataHandler`:
  `get_data`, cache, streams).
- **account access**: reads the real account and derives a Qi `Portfolio`
  (`reconstruct_portfolio()`), given an injected account reader that returns
  broker positions + cash; memoized per tick so account reads stay off the
  author-body hot path.
- **ordering**: owns `execution_client: LiveExecutionClient` wired with
  `venue=self, clients=self.clients, strategies=<this venue's strategies>`.
  It reconciles fills **broker-side** and does not mutate a separate Qi
  `Portfolio` — the next `reconstruct_portfolio()` sees the post-fill account.
- **session**: owns `calendar` via `AlpacaCalendar` (unchanged).

```python
class AlpacaVenue(BaseVenue):
    id = "alpaca"
    def __init__(self, *, data_source=None, clients=None, strategies=(),
                 account=None, calendar=None, execution_client=None, logger=None):
        super().__init__(data_source=data_source or AlpacaDataHandler(),
                         calendar=calendar, execution_client=None, logger=logger)
        self.clients = clients or build_alpaca_clients()
        self.account = account or AlpacaAccount(self.clients)  # reads positions+cash
        self.portfolio: Portfolio | None = None                 # derived, memoized per tick
        # The execution client is wired in __init__ (venue + clients + its
        # strategies); a host may inject one instead of letting us build it.
        self.execution_client = execution_client or LiveExecutionClient(
            venue=self, clients=self.clients, strategies=strategies, logger=self._logger)

    def reconstruct_portfolio(self) -> Portfolio:
        # Broker positions/cash -> a Qi Portfolio (via the same Fill machinery),
        # memoized per tick so repeated engine reads do not hit the broker.
        positions, cash = self.account.read()
        self.portfolio = portfolio_from_account(positions, cash)
        return self.portfolio
```

`BaseVenue` gains an optional `portfolio` attribute (default `None`) and the
account-access seam so the backtest venue and session-only stubs are
unaffected. `portfolio_from_account(positions, cash)` maps broker positions to
`Fill`s and feeds the same `Portfolio.apply_fill`, preserving parity (the Qi
`Portfolio` invariants still hold — the venue simply *presents* account state
as fills).

### D3 — The engine takes no portfolio input; it sources account + data from the venue

Remove the `portfolio` constructor parameter and the `TradingEngine.portfolio`
attribute entirely (engine.py:153 `self.portfolio = portfolio` is deleted; the
only use is `ShapeEventsInput.portfolio` at engine.py:436). Neither the trader
nor the backtester sets `engine.portfolio` anymore. In
`process_strategy(strategy, now, venue)`:

```python
account = getattr(venue, "portfolio", None)            # derived by the venue
if account is None and venue supplies account access:
    account = venue.reconstruct_portfolio()
handler = getattr(venue, "data_source", None) or self.data_handler  # ServeData
```

`ShapeEventsInput.portfolio` therefore receives the venue-derived `Portfolio`
(or `None` → the node's existing synthetic fallback). `warmup(now, venue=None)`
also reads `venue.data_source` when `self.data_handler is None` (today it
returns early, which would skip warm-up under venue-owned data). `self.data_handler`
is retained on the engine only as a ServeData fallback (the trader no longer
uses it); the account is never host-injected — it always comes from the venue.

### D4 — Backtest venue exposes its simulation ledger as account access

`BacktestVenue.portfolio` surfaces the simulation ledger its execution client
already holds (backtest.py `BacktestExecutionClient.portfolio`), so the same
engine path (no portfolio input) reads backtest account state through the
venue — parity by construction. The backtester therefore stops setting
`self.engine.portfolio = self.portfolio` (backtester.py:131); its simulation
ledger stays on the venue/execution client and is surfaced via account access.

### D5 — `UnifiedTrader` is a resolver plus a loop, not a state holder

The trader drops `self.data_handler`, `self.clients`, `self.market_schedule`,
`self.active_positions`, and the separately-wired `self.portfolio`. It keeps:

- a **resolver** that groups strategies by `config.venue` and constructs one
  `Venue` per id (an `AlpacaVenue(strategies=<this venue's strategies>)` for
  `"alpaca"`); unknown ids fail loudly via the registry. The
  "conflicting venues raise" guard is removed.
- a **data/stream driver**: per distinct venue data source,
  `source.reconcile_streams(union of that venue's strategies' subscriptions)`
  and `source.stop_streams()` on shutdown — through the venue, not a trader
  handler.
- a **session gate**: before dispatching a venue's strategies,
  `venue.is_open_at(now)`.
- an **account refresh**: before dispatching each venue's strategies each
  tick, call `venue.reconstruct_portfolio()` off the author-body path so the
  engine reads a fresh venue-derived account; recovery at boot is the same
  reconstruction from the broker. The trader's local-state persistence
  (`STATE_FILE`, `_save_state`, `_load_local_state`, and the per-tick write at
  trader.py:709) is **deleted**: the broker account is the sole source of truth
  and no `trader_state.json` snapshot is read or written.
- the engine mapping and thread pool (unchanged shape), each
  `TradingEngine(strategy, monitor_emit=...)` sourcing account/data from the
  venue (D3).

```python
class UnifiedTrader:
    def __init__(self, *, logger=None):
        self.config_sync, self.config = self._boot_config()
        self.strategies = load_strategies(self.config, self._client_ledger,
                                          self.logger, raise_on_empty=True)
        self.venues = resolve_venues(self.strategies)  # {venue_id: Venue}
        ...
    def process_strategy(self, strategy, now):
        now = to_utc_naive(now)
        self.engines[strategy.name].process_strategy(strategy, now,
                                                     self.venue_for[strategy.name])
```

### D6 — `strategy_loader` validates client names against a ledger, not a data handler

`load_strategies(config, clients, logger)` changes its second parameter from
`AlpacaDataHandler` to the venue-owned `clients` ledger, so a loader never
reads trading accounts from a data object. `raise_on_empty` and per-instance
stamping are unchanged.

### D7 — Snapshot-only recovery; delete the mirror and the session tracker

Delete `active_positions`, `_live_position_dict`, the legacy live-position
save/restore, and the now-unused `LivePositionDict` / `is_live_position`
(`quant/live/protocols.py`), plus `quant/utils/positions.py` docstring
follow-ons. Delete the trader's local-state persistence entirely
(`STATE_FILE`, `_save_state`, `_load_local_state`) and the now-unused
`save_state`/`load_state` helpers in `quant/live/utils.py` (+ their
`test_utils.py` tests). Drop `market_schedule.py` and its unit test; the main
loop gates on `venue.is_open_at(now)`. Leave `BacktestExecutionClient`'s
distinct `active_positions=[]` arg (its run ledger) untouched. The live source
of truth for open positions is the venue account access (broker); the
`Portfolio` snapshot API stays (core portfolio feature, tested in
`test_portfolio.py`) but is never called by the live trader.

### D8 — Import hygiene + linter

Hoist `from quant.core._utils import set_tick_dispatch_ns, tick_dispatch_ns`
to module level. Keep `from quant.config.ssm import SSMConfigSource`
(defers boto3) and the `quant.live.monitor.emit` imports (defers the
`quant[otel]` extra) inline with a comment naming the deferred dependency.
Enable ruff `PLC0415` in `pyproject.toml [tool.ruff.lint.select]`; mark the
deliberate lazy lines `# noqa: PLC0415`. `PLC0415` is chosen because it is
exactly "import not at top of file"; the pylint `PLC` group is not currently
selected (only `PLE`/`PLW`), which is why ruff passes today.

## Risks / Trade-offs

- **Broad blast radius** (venue, data handler, loader, engine, trader) →
  land resolver + engine/venue changes under the existing `UnifiedTrader`
  shape first and run the existing e2e/broker-parity/venue tests as the
  regression net before deleting `MarketSchedule` / `active_positions`.
- **Account reads on the decision path** → `reconstruct_portfolio()` is
  memoized per tick and refreshed by the trader off the author-body path (D2,
  D5), so the engine reads a cached venue-derived portfolio rather than
  hitting the broker mid-decide.
- **Portfolio "fills are the only mutator" invariant vs. broker-sourced
  portfolio** → the venue *presents* account state as a fill stream into the
  same `Portfolio.apply_fill` machinery (`portfolio_from_account`), so the Qi
  invariants (position state machine, metrics, parity) still hold; the live
  *source* of fills becomes the broker account, which is inherent to live
  execution.
- **Same-tick manage-pass visibility** → a fill reconciled with the broker is
  visible on the next tick's reconstruction, not mid-tick; manage passes are
  bar-driven (fire on the next due bar), so this matches existing scheduling.
- **Moving auth out of `AlpacaDataHandler` changes loader/tests** → sweep
  `data_handler.clients` references with `rg`; update loader callers and tests
  in the same PR so there is one coherent change.
- **Legacy position schema removal touches shared code** → `rg` every
  `LivePositionDict` / `is_live_position` reference before deletion; the
  backtest `active_positions=[]` name is unrelated and left intact.

## Migration Plan

1. Add `portfolio` + account-access seam to the venue and
   `portfolio_from_account`; venue wires itself in `__init__`; delete
   `TradingEngine.portfolio` and its `portfolio=` constructor param plus both
   callers' `engine.portfolio = ...` wiring; engine derives account/data from the
   venue; `BacktestVenue` surfaces its simulation ledger.
2. Rewire the trader as the resolver + loop (account refresh, session gate,
   stream driver); update loader + tests.
3. Switch the loop to `venue.is_open_at(now)`; delete `MarketSchedule` and its
   test.
4. Delete `active_positions`/`_live_position_dict`, the legacy schema, and the
   trader's local-state persistence (`STATE_FILE`, `_save_state`,
   `_load_local_state`, `_save_state()` per tick); recovery is the venue
   account reconstruction from the broker.
5. Add multi-venue / multi-handler / account-reconstruction /
   engine-no-portfolio-input / session-gate / import-placement tests.
6. Import hygiene + `PLC0415`; docs (`agents/live-trading.md`,
   `docs/deployment.md`, AGENTS.md index).

Rollback: the change is contained to venue/data/loader/engine/trader and
tests; reverting the commit restores the prior wiring.

## Open Questions

- Whether the account reader (`AlpacaAccount`) belongs on the venue class or
  on a small `quant.venue.alpaca` module helper; either satisfies the spec and
  can be decided during implementation.