# Proposal

## Why

The strategy's telemetry covered the decision record and the `DECIDE` timing,
but the fills a dispatch produces and the submission seam it pays had no
dedicated observability: fills were visible only inside the decision record,
and `DECISION_SUBMIT` was a registered span no producer emitted.

## What changes

Wording + normative extensions on two requirements:

- `observability` "Structured record rows stream as OpenTelemetry log records"
  — the per-frame decision record and each venue-reported fill stream to the
  OpenTelemetry log lane the instant they are made; records are sent on the
  SDK batch processor (off-thread), so the producer never blocks.
- `decision-engine` "Per-frame dispatch order" — the typed-`Order` submission
  runs inside the `SpanName.DECISION_SUBMIT` span, producing the
  `decision_submit_ns` latency histogram per submission.

## Notes

Both additions are hot-path-cheap: fills and submissions are rarer than
frames, and a missing emit hook is a no-op at zero cost.
