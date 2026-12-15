# Proposal

## Why

A three-lens review of the strategy-driven rewrite found the pipeline's
containment claim only half true and the live half of the parity claim not yet
delivered: a venue submission exception tore down the whole run mid-frame, the
reference strategy replayed its entire served history in live and then exited
for good, a live boot of the only shipped strategy died in the venue factory,
and a failed account read silently looked like an empty account.

## What changes

Two requirements are tightened:

- `decision-engine` "Per-frame dispatch order" — the typed-order submission is
  contained per order (a raising execution client never loses the frame or the
  run), and the fetch generator is closed when the run ends.
- `live-trading` "One worker thread per strategy runs strategy.run" — a live
  `fetch` delivers newly closed bars off a watermark and returns when caught
  up, and the worker re-invokes `run` until stopped.

## Notes

Backtest is unchanged (`run_start` bounds the replay), so goldens stay
byte-identical.