# Proposal

## Why

The `strategy-base-pipeline` archive shipped additive `Settled*` item types
and a `NaturalDataSurface` (`venue.subscribe` / `venue.get_quote` /
`get_window`) to prepare for event-driven live/quote/FRED work. They were
never implemented or consumed, and they duplicated the subscription-keyed
`DataSourceProtocol`. The delivered surface instead makes the venue's data
source the single read path: a registry of sources keyed by datatype, and a
fail-loud `get_data` that never returns a silently empty frame.

## What changes

Two requirements are reconciled to the delivered model:

- `data-access` — the "Settled item types and the natural venue data surface"
  requirement is replaced by "Venue data reads dispatch to a registered data
  source": the venue owns a datatype-keyed registry, reads go through
  `venue.get_data(subscription, start, end)`, and an unserved datatype raises
  loudly.
- `strategy-authoring` — "fetch is the strategy's data entry" drops the
  `venue.subscribe` / `venue.get_quote` spellings for the single
  subscription-keyed read.

## Notes

Wording + normative replacement only; the shipped subscription identity is
unchanged.