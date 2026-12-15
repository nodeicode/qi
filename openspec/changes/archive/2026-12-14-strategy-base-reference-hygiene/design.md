# Design

## D1 — The worked example mirrors the shipped reference

The snippet is rewritten from the actual `quant/strategies/example_equity/
strategy.py`: `StrategyBase` subclass, `fetch` (data entry over
`venue.get_data`) and `decide(data, portfolio)` returning typed `Order`s —
exits are opposite-side orders with a `tag`, matching the shipped authoring
surface.
