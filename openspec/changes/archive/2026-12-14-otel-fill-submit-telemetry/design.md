# Design

## D1 — Records and fills share one closed row kind set

The logs lane routes `decision` and `fill` rows (a closed set) to OpenTelemetry
log records; measurement rows (`decide_ns`, `decision_submit_ns`) stay on the
metric lane. Fills are rarer than frames, so a per-fill row adds nothing to
frames with no fills.

## D2 — Submission is a scored span

Each typed-`Order` submission runs inside `SpanName.DECISION_SUBMIT`, so the
metric lane gets a per-submission `decision_submit_ns` histogram without
touching the deterministic record.
