# Quickstart — Qi in under 5 minutes, no AWS

Goal: clone → install → run a backtest → run a paper dry-run, **without touching
AWS or entering any API keys**. Everything here runs on the reference
`example_equity` strategy against synthetic bars, so it works on a fresh
machine with nothing but Python 3.12 and `uv`.

## Prereqs

- Python 3.12 (the SDK pins exactly this minor version).
- [`uv`](https://docs.astral.sh/uv/) — the project uses one uv-managed workspace.

## 1. Clone and install

```bash
git clone https://github.com/nodeicode/qi.git
cd qi
uv sync
```

`uv sync` installs the single `quant` distribution plus the dev toolchain
(pytest, ruff, ty). The base install is brokerless — alpaca-py is an
optional extra (`quant[alpaca]`) and is **not** required for anything in this
guide.

> Reminder: the broker dep **is** present in this repo's own dev group so
> `uv run test` can run the live/golden suites in CI. A clean `pip install
> quant` elsewhere is truly brokerless — the library runs offline with synthetic
> bars, and live is an optional extra you never import.

## 2. Backtest the reference strategy

Q1 is a **library**: you drive the pipeline directly from a Python script or a
notebook. A zero-key offline backtest on the reference `example_equity` strategy
is a few lines. Its `fetch` reads `1h` bars, and the venue's session gate drops
intraday frames delivered while the market is closed, so the synthetic
daily bars are restamped inside the US session by a six-line handler — a
handler is any object with a `get_data` read, which is the whole point:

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
print("final_equity:", round(float(bt.equity_curve.iloc[-1]), 2))
PY
```

```text
entries: 1
final_equity: 132920.53
```

You get a deterministic result on any machine (synthetic bars, same inputs →
same trades/metrics). The backtester builds the run's replay handler over
whatever `data_handler` you pass and constructs the strategy with it through
`strategy_build`, so `fetch` reads it exactly as a live strategy reads its
broker-backed handler. Drop the argument and the default `AlpacaDataHandler`
(needs the `quant[alpaca]` extra and data credentials in the environment)
fetches real history instead — the run is still a backtest through the backtest
venue's fill simulation; only the handler injected into the strategy and the
venue's execution client differ (see `docs/deployment.md`).

`Backtester(strategy_or_None, start_date, end_date, ticker, *, …)` takes the
handler (`data_handler`, or `data_handlers` for several roles) and four run
knobs — `initial_capital`, `preload_days`, `data_delay`, `slippage` — plus
`strategy_build`, `portfolio`, `venue` and `verbose`. It takes no strategy
config: a strategy's config is its own object, and a config value the run needs
is copied onto the driver by the caller (as `example_equity`'s own config
documents).

## 3. Paper dry-run (zero-AWS dev mode)

Configuration belongs to the host, so a keyless dev dry-run is a small script
of your own: read a local JSON config file with `json` and resolve the named
strategy. No SDK config backend, no boto3, no Alpaca, no execution:

```bash
uv run python - <<'PY'
import json
from pathlib import Path

from quant.strategies import get_strategy
from quant.strategies.example_equity.config import ExampleEquityConfig

path = Path("paper_config.json")
if not path.exists():
    path.write_text(json.dumps({"strategies": [{"name": "example_equity"}]}))

for tick in range(3):
    payload = json.loads(path.read_text())
    for entry in payload.get("strategies", []):
        strategy = get_strategy(entry["name"])(ExampleEquityConfig())
        print(f"tick {tick}: {strategy.name} ready (paper)")
print("paper dry-run complete; exiting cleanly")
PY
```

The full paper/live host turns that read into a run loop around
`asyncio.run(strategy.run(venue, stop=...))` — see `examples/live_host.py`
and `docs/deployment.md`.

## 4. Verify the full suite (optional)

```bash
uv run test
```

Runs the whole suite (engine + data + backtest + live goldens) under the same
environment. Expect the full suite to pass (506 tests).

## Next steps

- `docs/extensibility.md` — add your own strategy / data handler / venue / execution client.
- `docs/architecture.md` — how the one pipeline stays parity-safe.
- `docs/deployment.md` — paper is the default; the host owns credentials and config.

## Notes

- **No AWS:** no IMDS, no boto3, no credentials — every offline path here is
  fully keyless via synthetic bars.
- **Deterministic:** synthetic bars mean the same invocation yields the same
  result on any machine.

## Cache location

Fetched market data is cached to one machine-level, user-writable root shared
by every worktree and clone: `QI_CACHE_DIR` if set, else `~/.qi/cache`
(POSIX) or `%LOCALAPPDATA%/qi/cache` (Windows). A fresh root self-heals — a
cache miss fetches from the provider and stores the result, so no setup is
needed before your first run.