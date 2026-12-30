<p align="center"><strong>Qi</strong> — <em>Quantitative Intelligence</em> primitives to model, research, and deploy mathematical rules in open markets.</p>

Qi is a lean, boring-Python SDK for quantitative research → backtest → paper → live, with a single decision pipeline shared byte-for-byte across environments so research results are truthful previews of live behavior _(research/live parity by construction, not by duplication)_.

It is the opposite of a heavyweight trading framework: no platform, no event-loop kernel, no internal message bus, no async-first core. Small seams — a strategy is one file + one registry line; a venue wires session + account + execution into one swappable unit; a data handler is one plain read the strategy owns; a portfolio is a position state machine — with sensible defaults (Alpaca, your own config object, pure-pandas) so the baseline install needs **zero** system dependencies and **zero** cloud.

## Why

The hard part of quant is not finding a signal — it is knowing your backtest tells the truth, and keeping a strategy honest between backtest and live. Qi engineers for that specifically:

- **One decision pipeline** (`StrategyBase.run`) runs identical in backtest and live; they differ only in the environment — the venue's execution client and the data handlers a host injects into the strategy at construction (a venue never serves data). Backtest↔live drift is structurally impossible.
- **Deterministic pipeline** — a golden, two-process replay test proves an identical decision sequence for identical inputs.
- **Adjusted-bar invariant** — signals run on adjusted bars; raw close is backtest-only.
- **Lean primitives you extend** — `quant.observability` is spans + an emitter, with `quant.monitor` as its telemetry lane; shadow signals, reconcile, dashboards are things you build on top.

## Quickstart

```bash
git clone https://github.com/nodeicode/qi.git
cd qi
uv sync                      # one distribution "quant"; pure-pandas, no system libs
uv run test                  # full suite (engine + data + backtest + live)
```

Q1 is a **library**: drive the pipeline from a script or a notebook. An offline
backtest on the reference equity strategy (no keys, no AWS):

```bash
uv run python - <<'PY'
import pandas as pd

from quant.backtest.backtester import Backtester
from quant.data import SyntheticDataHandler
from quant.strategies.example_equity.strategy import ExampleEquityStrategy


class SessionStampedBars:
    """Offline synthetic bars, restamped at 15:00 UTC (inside the session)."""

    def __init__(self, days: int = 300) -> None:
        self._daily = SyntheticDataHandler(days)

    def get_data(self, instrument, kind, cadence, start, end, *, use_cache=True):
        frame = self._daily.get_data(instrument, kind, cadence, start, end)
        frame = frame.copy()
        frame.index = frame.index + pd.Timedelta(hours=15)
        return frame


bt = Backtester(
    None,
    "2024-01-02",
    "2024-06-28",
    "SPY",
    data_handler=SessionStampedBars(),
    strategy_build=lambda env: ExampleEquityStrategy(bars=env.handlers["bars"]),
)
trades = bt.run_backtest()
bt.compute_equity_curve()
print("entries:", len(trades))
PY
```

```text
entries: 1
```

A keyless dev dry-run is a short script that reads a local JSON config;
live is a runnable host of your own (`examples/live_host.py`) — see
`docs/quickstart.md` (full
<5-minute clone→backtest→paper guide) and `docs/deployment.md` (live/systemd).
`docs/extensibility.md` covers adding your own strategy / data handler / venue / execution client.

`uv run test -m live` scopes the folded live layer; `-m data` / `-m backtest` the engine data/backtest tests.

## Layout

```
src/quant/            # the SDK — one distribution
  core/               # decision engine (one pipeline)
  data/               # data handlers + live stream/in-memory store + cache
  backtest/           # driver, fill simulation, metrics
  strategies/         # example_equity (reference) + registry/entry-points
  venue/              # venue: identity + session + account + execution
  portfolio/          # portfolio / position state machines
  instruments/        # instrument ontology
  monitor/            # telemetry lane: spans + OpenTelemetry emit (no runtime)
  observability.py    # spans (age ∥ duration) + emitter interface
  utils/              # time, cadence and fill pricing helpers
examples/             # runnable hosts outside the SDK surface
```

## Extension model

- **Add a strategy** → one class (owns the handlers it reads and its own config) + one registry line.
- **Add a data handler** → one object with `get_data(instrument, kind, cadence, start, end)`.
- **Add a venue** → implement the venue protocol (`AlpacaVenue` / `BacktestVenue` ship).
- **Add an execution client** → one `submit(order, *, now, cadence) -> Fill` behind the venue's execution seam.
- **Add a strategy pack** → register via the `quant.strategies` entry-point group; no fork.

## License

Qi is licensed under the **PolyForm Internal Use License 1.0.0** — see [LICENSE](LICENSE) for full terms.

- **Allowed:** Clone, modify, backtest, and trade live for your own personal or internal business operations.
- **Not allowed:** Reselling, redistributing, bundling into commercial products, or offering Qi as a hosted service/SaaS.

For commercial redistribution or licensing inquiries, contact `lohitaryan20@gmail.com`.
