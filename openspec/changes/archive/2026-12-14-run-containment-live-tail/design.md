# Design

## D1 — Containment is symmetric

`decide` was fenced inside its span; submission was not. A live execution
client raises on ordinary broker conditions, so each submit is fenced too: the
frame is still recorded, sibling fills survive, and later frames dispatch. The
fetch generator is closed in a `finally` so author cleanup runs at run end.

## D2 — Live is a tail, not a replay

A live `fetch` starts at the newest closed bar on a fresh boot and at a
strategy-held watermark afterwards, honouring `stop`; when caught up it returns
and the worker re-invokes `run` after a bounded wait. Backtest passes
`run_start` and keeps the deterministic replay.

## D3 — A missing account is loud

A failed venue account read logs loudly and prefers the venue's last known
portfolio instead of presenting a synthetic empty account, which would defeat
an author's exit pass and concurrent-position gate.