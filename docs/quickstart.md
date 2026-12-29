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
(pytest, ruff, ty). The base install is brokerless — alpaca-py/boto3 are
optional extras (`quant[alpaca]`, `quant[ssm]`) and are **not** required for
anything in this guide.

> Reminder: the broker/AWS deps **are** present in this repo's own dev group so
> `uv run test` can run the live/golden suites in CI. A clean `pip install
> quant` elsewhere is truly brokerless — the library runs offline with synthetic
> bars, and live is an optional extra you never import.

## 2. Backtest the reference strategy

Q1 is a **library**: you drive the pipeline directly from a Python script or a
notebook. A zero-key offline backtest on the reference `example_equity` strategy
is a few lines — synthetic bars need no network and no API keys:

```bash
uv run python - <<'PY'
from quant.backtest.backtester import Backtester
from quant.data import SyntheticDataHandler
from quant.strategies.example_equity.strategy import (
    ExampleEquityConfig,
    ExampleEquityStrategy,
)

cfg = ExampleEquityConfig()
bt = Backtester(
    cfg,
    None,
    "2024-01-02",
    "2024-06-28",
    "SPY",
    data_handler=SyntheticDataHandler(),
    strategy_build=lambda env: ExampleEquityStrategy(
        env.config, bars=env.handlers["bars"]
    ),
)
trades = bt.run_backtest()
bt.compute_equity_curve()
print("entries:", len(trades))
print("final_equity:", round(float(bt.equity_curve.iloc[-1]), 2))
PY
```

You get a deterministic result on any machine (synthetic bars, same inputs →
same trades/metrics). The backtester builds the run's replay handler over
whatever `data_handler` you pass and constructs the strategy with it through
`strategy_build`, so `fetch` reads it exactly as a live strategy reads its
broker-backed handler. Drop the argument and the default live handler
fetches real history instead — the run is still a backtest through the backtest
venue's fill simulation; only the handler bound to the strategy and the venue's
execution client differ (see `docs/deployment.md`).

## 3. Paper dry-run (zero-AWS dev mode)

A keyless dev dry-run is just the runtime-config path: poll a local config file
through `FileConfigSource` + `ConfigSync` and resolve the named strategy. No
boto3, no Alpaca, no execution:

```bash
uv run python - <<'PY'
import json
from pathlib import Path

from quant.config import ConfigSync, FileConfigSource
from quant.strategies import get_strategy
from quant.strategies.example_equity.strategy import ExampleEquityConfig

default_cfg = ExampleEquityConfig()

path = Path("paper_config.json")
if not path.exists():
    path.write_text(json.dumps({"strategies": [{"name": "example_equity"}]}))

sync = ConfigSync(FileConfigSource(path))
for tick in range(3):
    cfg = sync.poll()
    if cfg is not None:
        for entry in cfg.get("strategies", []):
            strat = get_strategy(entry["name"])(default_cfg)
            print(f"tick {tick}: {strat.name} ready (paper)")
    else:
        print(f"tick {tick}: config unchanged")
print("paper dry-run complete; exiting cleanly")
PY
```

The full paper/live trader turns this poller into a run loop — see
`docs/deployment.md` for the runnable `UnifiedTrader` snippet (a script or
systemd unit).

## 4. Verify the full suite (optional)

```bash
uv run test
```

Runs the whole suite (engine + data + backtest + live goldens) under the same
environment. Expect the full suite to pass (640 tests).

## Next steps

- `docs/extensibility.md` — add your own strategy / data handler / venue / execution client.
- `docs/architecture.md` — how the one pipeline stays parity-safe.
- `docs/deployment.md` — paper is the default; the SSM-backed prod path.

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