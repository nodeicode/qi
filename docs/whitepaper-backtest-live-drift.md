# Eliminating Backtest↔Live Drift

### One decision pipeline for production options execution

**Author:** nodeicode · **Status:** draft v1 · **Repo:** `quant-engine` (private)
· **Companion docs:** `docs/evaluation-methodology.md`, `docs/architecture.md`

---

## Abstract

Most algorithmic strategies die not for lack of alpha but for **backtest–live
drift**: the live system is a separate, sloppier reimplementation of the idea
that was backtested, so the thing that was validated on paper never really
runs in production. This paper describes a concrete, working alternative: a
production strategy run in which the **exact same decision pipeline** —
`StrategyBase.run` — executes in backtest and live, differing only in the
**venue** (whose execution client turns a decision into a fill). The invariant
is maintained by construction, not by convention, and is enforced operationally
by a sidecar that re-runs the backtest's decision logic live and diffs it
against actual decisions.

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

The strategy owns the decision in one inherited function (`StrategyBase.run`),
and both environments drive it:

```
production:  trader → strategy.run(venue=AlpacaVenue, source=live stamps)
backtest:    driver → strategy.run(venue=BacktestVenue, source=timeline)
```

The entire decision — data entry, manage exits, entry gate, signal evaluation,
sizing — is identical. The **venue** is the thin, injected environment seam:
the backtest venue returns a simulated fill; the live venue routes an actual
order through its execution client. Everything the optimizer or reviewer wants
to inspect lives in one place, so there is structurally no "live version" of
the logic to drift.

Two invariants make this sound rather than cosmetic:

- **Adjusted-bar discipline.** Signals evaluate on adjusted bars in both worlds;
  raw close is backtest-only. Because adjusted `Close == Raw_Close` on the
  decision bar (factor 1.0 after the last corporate action), the run path sees
  the same price in backtest and live — no lookahead from unadjusted history,
  and no "different data" excuse for divergence.
- **Strategy-owned cadence.** Cadence is the strategy's own: `fetch` decides
  when and what it publishes, and the venue session calendar gates each
  dispatched run. Both worlds run the same `fetch`/`decide` on the same frames,
  so the decision cadence is identical by construction — no ad-hoc clocks or
  intra-`decide` fetches.

## 3. Enforcing trust at runtime: the sidecar

"One pipeline" is a strong *structural* guarantee, but data and order handling
can still drift. So the system adds an **operational guarantee**: a sidecar
process that, live, re-runs the backtest's decision function
(`shadow_entry_signal`, `shadow_manage_exit`) on the same bars and diffs it
against what the live path decided. Divergence is surfaced as a named sentinel
(`signal_drift`, `manage_exit_drift`, `shadow_bar_missing`), and orders are
reconciled to position.

The sidecar is deliberately **out-of-band** — its own process and GIL, fed over
an IPC queue, async and non-blocking — so the thing that watches the hot path
never perturbs the timing it was built to measure.

## 4. What this buys

- **A single artifact of truth.** One function, read once, is the whole
  strategy. Review the pipeline and you have reviewed backtest and live.
- **Drift is caught, not discovered.** When live diverges, a named sentinel
  fires, not a mysterious weekend loss.
- **Backtests are honest by construction** about *logic* (there is no second
  implementation to silently overfit); the residual honesty concerns — data,
  fills, execution realism — are addressed explicitly by the shadow/reconcile
  layer and the evaluation methodology.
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
it with discipline, this engine removes it by construction: one decision
pipeline, differing only in the executor, with a shadow sidecar that re-derives
the reference decision live and flags any divergence. The result is a system
where "what I validated" and "what I run" are the same artifact — which is the
property that makes a backtest trustworthy at all.

---

*This document is engineering methodology. It contains no strategy
performance, parameters, or private alpha.*