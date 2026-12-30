# Deployment — paper by default, your host owns the process

Qi is designed to run **paper by default and prod only when you opt into it**.
The base install is brokerless and needs no cloud: every development path works
offline with synthetic bars. Live/prod paths add an optional extra and
credentials, never inline secrets.

Qi ships no live runtime. There is no trader process, no supervision loop and
no configuration poller in the SDK: a deployment writes a **host** — a script
that builds the broker clients, constructs the venue and the strategy's data
handler, wires telemetry, polls whatever configuration it owns, and runs
`asyncio.run(strategy.run(venue, stop=...))` in a loop it controls.
`examples/live_host.py` is that host: a short, runnable reference you copy and
edit, not an importable SDK module.

## Tiers

| Tier | How | Needs | Notes |
|---|---|---|---|
| Dev / paper dry-run | your own script reads a local JSON config | none | offline, keyless |
| Backtest (offline) | `Backtester` + `SyntheticDataHandler` | none | synthetic bars, deterministic |
| Portfolio report | `Portfolio.from_snapshot(...)` | none | snapshot or demo metrics |
| Paper/live | a host of yours (`examples/live_host.py`) | `quant[alpaca]` + broker credentials | real venue fills |

## Paper is the default (zero-AWS dev mode)

The development path never touches AWS or a broker. A dry-run reads a local
JSON config file with `json` and constructs the reference strategy — see
`docs/quickstart.md` §3. Configuration is the host's own; there is no backend
to select and no SDK code reads it.

## Paper/live with a real venue

Install the broker extra, export the credentials your host reads, and run the
host — a cron/systemd unit runs that script:

```bash
uv sync --extra alpaca            # or: pip install 'quant[alpaca]'
export ALPACA_PAPER_API_KEY=<...>      # paper or live key
export ALPACA_PAPER_API_SECRET=<...>
PYTHONPATH=quant/src python examples/live_host.py
```

The venue takes the clients ledger the host built and **never reads
credentials itself**, so a missing extra or a missing key is your host's error
to report, at construction, before anything trades. Point it at a
paper/hardened Alpaca account for a true paper run; the live account state is
read from the broker (the venue's account access is the source of truth) — no
local portfolio snapshot file is read or written.

Handlers are built by the host and injected into the strategy's constructor, so
each strategy holds what it reads from construction on. On shutdown the host
calls `handler.stop_streams()` on the handlers it built, and reads fall back to
the market-data cache, which lives at one machine-level root (`QI_CACHE_DIR`,
else `~/.qi/cache`) shared by every checkout.

Telemetry is the host's to wire: one call to
`quant.monitor.configure_telemetry(...)` returns an emit hook (or `None` when
no exporter is configured), and the host hands that hook to the strategies it
runs. Metrics, structured log rows and spans are base dependencies; only OTLP
export over the network needs the `quant[otel]` extra.

## Config in production

Whatever you would have put in a config service, your host reads itself — an
SSM parameter, a Vault path, a mounted file — and applies to the running
strategy. `examples/live_host.py` polls a local JSON file on its own timer and
sets the keys onto the running strategy's config object; swapping that reader
for SSM is host code, not an SDK feature, and keeps config and credentials in
the same place the process already gets its keys from. A strategy's config is
its own dataclass — Qi defines no config schema, no config backend and no
config module to import.

## Environment contract

| Env var | Purpose |
|---|---|
| `ALPACA_PAPER_API_KEY` / `ALPACA_PAPER_API_SECRET` | Alpaca paper credentials, read by the example host |
| `ALPACA_API_KEY` / `ALPACA_API_SECRET` | data credentials a data handler reads from the environment (the example host defaults them to the paper pair) |
| `QI_HOST_CONFIG` | local JSON config path the example host polls (default `live_config.json`) |
| `MONITOR` | `0` disables telemetry in the example host |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP base URL for the monitor (needs `quant[otel]`) |
| `QI_CACHE_DIR` | Override the machine-level market-data cache root (default `~/.qi/cache` on POSIX, `%LOCALAPPDATA%/qi/cache` on Windows) |

## Security

- No credentials, `.env`, or `*.pem`/`*.key`/`*.p12` files are tracked.
- A host reads credentials from its environment or a secret store at runtime,
  never inline.
- The public repo ships no secrets by construction; report vulnerabilities via
  `SECURITY.md`.

## Prod runbook sanity

1. Base install green: `uv run test` (suite incl. the offline data/backtest/live paths).
2. Paper dry-run green: the host's own config reader runs keyless.
3. Paper (real venue) green: the host runs a strategy on a paper account.
4. Then point the host at a hardened live account.
