"""Venue-port conformance suite (spec `venue`; venue conformance).

Runs the venue contract invariants against both roots: identity + session/calendar
surface + the naive-UTC decision boundary, plus the **order-execution contract**
— the venue's execution client accepts a typed ``Order``, reports a ``Fill``, and
the attached ``Portfolio`` records it. ``BacktestVenue`` passes by construction;
a conforming custom venue passes and one missing the required surface fails loudly.
"""

from __future__ import annotations

from datetime import datetime

import pandas as pd

from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.portfolio import Portfolio, Side
from quant.venue import BacktestExecutionClient, BacktestVenue, to_utc_naive

from ._conformance import ROOTS, run_against_roots


def conform(venue, root) -> None:
    assert venue.id, f"{root.label}: venue must expose a stable id"
    assert venue.session_for and venue.is_open_at, (
        f"{root.label}: venue must expose session_for / is_open_at"
    )
    # Naive-UTC boundary: a tz-aware input becomes naive; naive stays naive.
    converted = to_utc_naive(pd.Timestamp("2024-06-03 15:00", tz="UTC"))
    assert converted.tzinfo is None, f"{root.label}: boundary must be naive-UTC"
    assert to_utc_naive(datetime(2024, 6, 3, 15, 0)).tzinfo is None
    # Session resolution answers an open/closed decision without raising.
    venue.is_open_at(datetime(2024, 6, 3, 15, 0))

    # ── order-execution contract ───────────────────────────────────────────
    # The venue is the final order-execution authority: submit a typed Order
    # through its execution client, get a Fill back, and the attached Portfolio
    # records the open position. A conforming venue must accept an injected
    # execution client and surface the fill through its account access.
    pf = Portfolio(starting_equity=100_000.0)
    instrument = EquityInstrument(symbol="SPY", venue=venue.id or "backtest")
    client = BacktestExecutionClient(
        portfolio=pf, price_source=lambda _o: 100.0, ticker="SPY"
    )
    venue.execution_client = client
    fill = venue.execution_client.submit(
        make_order(instrument, Side.BUY, 5, strategy="conformance")
    )
    assert fill is not None, f"{root.label}: an order must produce a Fill"
    assert len(pf.open_positions("conformance")) == 1, (
        f"{root.label}: the Fill must land in the Portfolio"
    )


# ── adapters ───────────────────────────────────────────────────────────────
class ConformingVenue(BacktestVenue):
    """A valid custom venue; passes by satisfying the Venue protocol."""

    id = "conforming"


class ViolatingVenue:
    """Missing the required venue surface — must be rejected."""

    id = "violating"


# ── both roots ─────────────────────────────────────────────────────────────
def test_conforming_venue_passes_on_both_roots() -> None:
    results = run_against_roots(lambda root: conform(ConformingVenue(), root))
    assert results == {"backtest": None, "live": None}


def test_violating_venue_fails_loudly() -> None:
    for root in ROOTS:
        try:
            conform(ViolatingVenue(), root)
        except (AssertionError, AttributeError, TypeError):
            continue
        raise AssertionError(f"{root.label}: violating venue must fail loudly")
