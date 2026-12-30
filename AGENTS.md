# AGENTS.md — Qi working agreement

For human contributors **and** AI agents. Read this before changing anything.

## 0. What this repo is

**Qi** (`nodeicode/qi`, public, PolyForm Internal Use 1.0.0) is a lean, boring-Python SDK for
quantitative research → backtest → paper → live. One decision pipeline
(`quant.core.strategy.StrategyBase.run`) runs byte-for-byte identically in
backtest and live — only the environment differs (the venue's execution client
and the data handlers a host injects) — so research results are
truthful previews of live behavior. Qi is the public foundation cut from a
private production superset; the public story is `README.md`.

This repo is mid-rebuild: the contract is the capability specs under
`openspec/specs/` (one directory per capability, each stating requirements and
the scenarios that prove them), mirrored into the agent docs under `agents/`.
Read the spec for the capability you are changing before touching the SDK shape.

## 1. Invariants (do not break without discussion)

1. **One pipeline.** Backtest and live both run `StrategyBase.run(venue)`;
   live and backtest differ **only** in the environment: the venue's execution
   client and the concrete data handlers a host injects into the strategy at
   construction. A venue never holds or serves data.
2. **Adjusted-bar invariant.** Signals run on adjusted bars only; `Raw_Close`
   is backtest-only execution.
3. **The strategy owns its schedule and its config.** `fetch` decides what to
   read and when, through the handlers the strategy holds; `decide` is a pure
   function of the delivered frame and the portfolio — it never reads data,
   polls a timer or reads a clock. `config` is the strategy's own object (its
   own dataclass, its own field names): the base stores whatever it is handed
   and reads no field of it.
4. **Determinism.** Pipeline decisions are a pure function of (strategy, its
   config, bars, venue effects), guarded by two-process golden replay tests
   (`quant/tests/backtest/test_determinism_two_process.py`,
   `test_golden_regression.py`).
5. **Import layering is enforced by a test** (`quant/tests/test_import_layering.py`),
   not a linter: `quant.utils` is a leaf; `quant.backtest` / `quant.strategies`
   are terminal leaves. Package-internal modules get a `_private.py` suffix; a
   sanctioned cross-leaf import carries an inline `# layering-ok` on its line.

## 2. Security rules (non-negotiable)

- `.env`, `*.pem`, `*.key`, `*.p12` are gitignored — keep it that way. Never
  `git add -f` them.
- No credentials in code, docs, or commit messages. Rotate anything that
  touched a committed surface.
- This public repo contains no secrets by construction; real credentials run
  in the private ops path only (AWS SSM, fetched at runtime, never inline).
- `git log --all` must stay free of credential/token/.pem/.env paths.
- Report vulnerabilities via `SECURITY.md` (GitHub private security advisory).

## 3. Command map

- `uv run test` — full suite via `quant/tests/_runner.py` (`-m data|backtest|
  strategies|live|unit` scopes a module; `-k` passes through to pytest).
- `uv run ruff check .` / `uv run ruff format .` — lint/format (pre-commit
  config: `quant/.pre-commit-config.yaml`).
- `uv run ty check` — strict type checking (`quant/ty.toml`).
- CI (`.github/workflows/ci.yml`) runs uv sync + ruff + the one suite on every
  push/PR to `main`.
- Q1 is a **library**, not a CLI — primitives and the pipeline are imported
  directly
  (offline backtest: `Backtester` + `quant.data.SyntheticDataHandler`; live: a
  host script of your own — `examples/live_host.py` is the recipe). See
  `docs/quickstart.md` and `docs/deployment.md`.

## 4. Layout

| Path | Responsibility |
|---|---|
| `quant/src/quant/core/` | Decision engine (one pipeline) |
| `quant/src/quant/data/` | Data handlers + MemBars fast path + cache |
| `quant/src/quant/backtest/` | Backtest driver, fill simulation, metrics |
| `quant/src/quant/strategies/` | `example_equity` + `get_strategy` registry / entry points |
| `quant/src/quant/monitor/` | Telemetry lane (spans + OpenTelemetry emit) for the observability primitive |
| `quant/src/quant/venue/` | Venue primitive: identity + session + account + execution |
| `quant/src/quant/portfolio/` | Portfolio / position state machines |
| `quant/src/quant/instruments/` | Instrument ontology |
| `quant/src/quant/utils/` | Time, cadence and fill pricing helpers |
| `quant/src/quant/observability.py` | Spans (age ∥ duration) + emitter interface |
| `quant/tests/` | The one test suite (incl. import-layering + goldens) |
| `examples/` | Runnable hosts and recipes outside the SDK surface (`live_host.py`) |
| `agents/` | Per-subsystem agent docs (invariants + extension points — see §6) |
| `docs/` | primitives index (§5) / quickstart / extensibility / architecture / deployment / evaluation-methodology / whitepaper-backtest-live-drift |
| `openspec/` | Capability specs (`openspec/specs/`) + the archive of past changes |

## 5. Closed primitives (counted set)

The SDK exposes a closed, counted set of **7 primitives** (full index with
derivation + tier tags: `docs/primitives.md`; the matching spec is
`openspec/specs/agent-context/`). Keep the three in sync when the set changes:

| # | Primitive | Derivation | Tier |
|---|---|---|---|
| 1 | venue (`quant.venue`) | parity-load-bearing | port |
| 2 | portfolio (`quant.portfolio`) | parity-load-bearing | pinned |
| 3 | position (`quant.portfolio`) | parity-load-bearing | pinned |
| 4 | instrument (`quant.instruments`) | parity-load-bearing | port (type) / pinned (ontology root) |
| 5 | observability (`quant.observability`) | universal-seam | port (emitter) / pinned (span keys) |
| 6 | data (`quant.data`) | universal-seam | port |
| 7 | engine (`quant.core.strategy`) | parity-load-bearing | pinned |

**Parity-load-bearing** = backtest/live disagreement would lie; **universal-seam**
= every strategy touches it. **Pinned** = the spine (least replaceable);
**port** = replaceable behind per-port conformance (see
`quant/tests/extensions/test_conformance_*.py`). A composed convenience (e.g. a
universe) is a concept (`docs/concepts/`), never an 8th primitive. There is no
config primitive: a strategy owns its config object and the SDK defines no
config schema, backend or poller.

## 6. Per-subsystem agent docs (index)

Each v1 subsystem has a dedicated agent-facing doc under `agents/` capturing
what lives there, its local invariants, and its extension points. Read the one
for the area you are changing. Links reference files in this tree (resolve-checked):

| Doc | Subsystem | Covers |
|---|---|---|
| [`agents/decision-engine.md`](agents/decision-engine.md) | engine | one pipeline, determinism, the strategy-owned schedule |
| [`agents/portfolio.md`](agents/portfolio.md) | portfolio | fills-only Position, aggregation, snapshot/recovery |
| [`agents/venue.md`](agents/venue.md) | venue | broker+session+account unit (no data), naive-UTC, backtest determinism |
| [`agents/data-access.md`](agents/data-access.md) | data | concrete handlers and their `get_data` read, settled-bar rule, offline example |
| [`agents/observability.md`](agents/observability.md) | observability | spans (age ∥ duration), emitter, extension |
| [`agents/strategy-sdk.md`](agents/strategy-sdk.md) | strategy authoring | `StrategyBase` fetch/decide/run, strategy-owned handlers injected at construction, the registry `build=` instruction, one registry line, add-a-strategy example |
| [`agents/live-trading.md`](agents/live-trading.md) | live host | host recipe: build clients → venue → handler → telemetry → own config poll → `strategy.run`; Qi ships no supervisor |

Per-port conformance for the replaceable primitives ships as tests
(`quant/tests/extensions/test_conformance_*.py`), not as separate docs: venue,
portfolio and instrument each have a suite a replacement must pass. The public
story is `README.md`. `docs/extensibility.md` holds the runnable add-a-recipe
examples.

## 7. Comment hygiene (self-contained comments)

Every comment, docstring, and inline `#` note in this repo must be fully
**self-contained**: a reader should understand it from the words on the line
alone, with no outside context required. Concretely:

- **No plan references.** Never cite design letters, ticket numbers, or task
  ids (e.g. "see D11", "per plan P4", "task 11.x") as the explanation for
  code. If a design choice matters, state *what* it is and *why* in the
  comment itself.
- **No private names.** No references to internal team/project names, docs
  outside this tree, or assumptions a stranger to the project would not hold.
- **State the reason, not the number.** A link to `docs/…` / `agents/…` may
  *supplement* an explanation but must never *replace* it — the comment alone
  must carry the meaning.
- **Links must resolve.** Any doc/agent reference must point to an existing
  file in this tree.

The goal: comment as if each line were read in isolation by someone who has
never seen the plan or the surrounding project. Every comment must be
understandable **end-to-end from its own words alone** — it must never
reference plans, tickets, ports, or any other context a reader would have to
go look up to understand; the meaning has to be fully carried by the comment
itself.

## 8. Where to look next

- `README.md` — the library-first quickstart and the extension model.
- `docs/quickstart.md` — <5-minute clone → backtest → paper, no keys.
- `openspec/specs/` — the capability contracts this repo is built against.
- Per-subsystem agent docs (`agents/*.md`) — index in §6.

## 9. Definition of done

- [ ] Fits the capability spec it changes; does not break an invariant in §1.
- [ ] `uv run test` green; `ruff check .` / `ruff format .` clean.
- [ ] No secrets added; no tracked secret paths touched.
- [ ] README/docs updated where behavior changed, and every doc snippet still
      matches the shipped signature.
- [ ] Touches the decision pipeline? The golden and parity tests guard it (see
      `docs/whitepaper-backtest-live-drift.md`).
