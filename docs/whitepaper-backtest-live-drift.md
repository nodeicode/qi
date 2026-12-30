# Eliminating Backtest↔Live Drift

### One decision pipeline for production options execution

**Author:** nodeicode · **Status:** draft v1 · **Repo:** `nodeicode/qi`
· **Companion docs:** `docs/evaluation-methodology.md`, `docs/architecture.md`

---

## Abstract

Most algorithmic strategies die not for lack of alpha but for **backtest–live
drift**: the live system is a separate, sloppier reimplementation of the idea
that was backtested, so the thing that was validated on paper never really
runs in production. This paper describes a concrete, working alternative: a
production strategy surface in which the **exact same decision pipeline**
executes in backtest and live, differing only in the **environment** — the
venue (whose execution client turns a decision into a fill) and the concrete
data handlers a host injects into the strategy. The invariant is maintained by
construction, not by convention, and
is enforced operationally by the telemetry lane plus consumers a team builds on
it (a shadow decision path, a divergence check), which re-run the backtest's
decision logic live and diff it against actual decisions.

## 1. The problem

A quant strategy is two artifacts that must agree: the *idea* (a rule for when
to enter/exit, expressed in indicators) and the *plumbing* (data, scheduling,
order submission). In a typical shop these become **two codebases**:

1. A **backtest** — idealized: perfect historical bars, no latency, no partial
   fills, no live scheduling.
2. A **live system** — a rewrite that must handle real-time data, throttles,
   fills, and restarts.

Both are constantly edited. Over time they drift: the backtest uses adjusted
bars and the live path uses a different source; the backtest enters on
yesterday's signal but live schedules differently; the backtest assumes an exit
bar that live's clock never produces. Each drift is small and plausible; a bad
week can be rationalized away. The result is that the strategy you validated is
not the strategy you run, and nobody has a single artifact that says what it
*actually* does in both worlds.

## 2. The core design: one pipeline, swap the venue

The strategy base centralizes the decision in one function
(`StrategyBase.run`), and both environments call it:

```
live:        host → asyncio.run(strategy.run(alpaca_venue))
backtest:    driver → asyncio.run(strategy.run(backtest_venue))
```

The entire decision — session gate, entry/exit evaluation, sizing, submission —
is identical. The **venue** is the thin environment seam: the backtest venue's
execution client returns a simulated fill; the live venue's client routes an
actual order. A venue never serves market data, so the other half of the
environment is the handlers a host injects into the strategy — a per-run replay
handler in backtest, a broker-backed one live — and both answer the same
`get_data(instrument, kind, cadence, start, end)` read over the same canonical
bar frame. Everything the optimizer or reviewer wants to inspect lives in
`fetch` + `decide` + ``run``'s dispatch, so there is structurally no "live
version" of the logic to drift.

Two invariants make this sound rather than cosmetic:

- **Adjusted-bar discipline.** Signals evaluate on adjusted bars in both worlds;
  raw close is backtest-only. Because adjusted `Close == Raw_Close` on the
  decision bar (factor 1.0 after the last corporate action), the strategy sees
  the same price in backtest and live — no lookahead from unadjusted history, and
  no "different data" excuse for divergence.
- **The strategy owns its schedule.** `fetch` is the generator that decides
  when a decision happens — reading the series it holds, never polling a clock
  and never reading data inside the author body. A bar is a bar whether it comes
  from history or the feed, so the decision cadence is identical by
  construction.

## 3. Enforcing trust at runtime: the telemetry lane and its consumers

"One pipeline" is a strong *structural* guarantee, but data and order handling
can still drift. So the system adds an **operational guarantee**: the
observability primitive (``Span`` timings + every frame's deterministic record,
carried through the emit hook) ships in every install, the built-in lane
(`quant.monitor`) exports it over OpenTelemetry, and a consumer diffs live
behavior against the reference decision on the same bars. Divergence is
surfaced as a named sentinel, and orders are reconciled to position.

That consumer is not SDK surface — Qi ships the seam, and a team builds the
diff on top of it. The watcher is deliberately **out-of-band** — a sink over
the emit hook, async and non-blocking, with every exporter on a batch processor
of the SDK's own — so the thing that watches the hot path never perturbs the
timing it was built to measure.

## 4. What this buys

- **A single artifact of truth.** One function, read once, is the whole
  strategy. Review the pipeline and you have reviewed backtest and live.
- **Drift is caught, not discovered.** When live diverges, a named sentinel
  fires, not a mysterious weekend loss.
- **Backtests are honest by construction** about *logic* (there is no second
  implementation to silently overfit); the residual honesty concerns — data,
  fills, execution realism — are addressed explicitly by the shadow/reconcile
  consumers a team builds on the telemetry lane and by the evaluation
  methodology.
- **Reviewable.** A hiring engineer or auditor can clone, run the pipeline, and
  independently confirm the live path and backtest path are the same code.

## 5. Honest limitations

- One pipeline eliminates *logic* drift, not *execution* drift: fills, slippage,
  and capacity are separate concerns. They are tracked (latency/slippage
  telemetry) but not solved by this design.
- Formal out-of-sample / walk-forward evaluation is the intended next tightening
  (not yet shipped); today the regime + parameter-plateau + shadow checks are the
  shipped discipline.
- The guarantee depends on the shadow logic being kept in lockstep with the live
  decision path; drift sentinels make a lapse visible, but they do not make it
  impossible.

## 6. Conclusion

Backtest-live drift is the quiet killer of quant strategies. Rather than fight
it with discipline, this design removes it by construction: one decision
pipeline, differing only in the venue's execution client and the data handlers
a host injects, with a telemetry lane that makes both environments comparable
and lets a team re-derive the reference decision live and flag any divergence.
The result is a system
where "what I validated" and "what I run" are the same artifact — which is the
property that makes a backtest trustworthy at all.

---

*This document is engineering methodology. It contains no strategy
performance, parameters, or private alpha.*