# Design

## D1 — The registry keys by datatype, not by a natural surface

`BaseVenue` holds `_data_sources: dict[str, DataSourceProtocol]` keyed by
datatype value; the bars root attaches via `data_source` (constructor or the
host attach-after pattern), other datatypes via `add_data_source(datatype,
source)`. `venue.get_data(subscription, …)` dispatches to the source for
`subscription.datatype` and raises a readable `ValueError` when none is
attached — a missing root is a wiring bug, not a valid read of nothing.

## D2 — One strategy-facing read

Strategies name data only by subscription; the natural
instrument/cadence spellings and the `Settled*` item types are gone.