"""The servable-end clamp: warm on demand instead of failing the read.

Alpaca refuses a historical request that reaches into its recent-SIP window — and
refuses the *whole* request, not just the recent rows. A tail repair that ends at
"now" therefore fails even though every older bar in it is permitted, which is
what made a live read raise on the first pass of a stale cache.
"""

from __future__ import annotations

import datetime

import pandas as pd

from quant.data.data_handler import AlpacaDataHandler


def _handler() -> AlpacaDataHandler:
    return object.__new__(AlpacaDataHandler)


def test_a_future_facing_end_is_pulled_back_to_the_guard() -> None:
    handler = _handler()
    now = pd.Timestamp.now(tz="UTC").tz_localize(None)

    servable = pd.Timestamp(handler._servable_end(now))
    boundary = now - handler._RECENT_SIP_GUARD

    assert servable <= boundary + pd.Timedelta(seconds=1)
    assert (boundary - servable).total_seconds() < 2.0


def test_an_old_end_is_passed_through_unchanged() -> None:
    handler = _handler()
    old = pd.Timestamp.now(tz="UTC").tz_localize(None) - datetime.timedelta(days=3)

    assert pd.Timestamp(handler._servable_end(old)) == old


def test_a_tz_aware_end_is_normalised() -> None:
    handler = _handler()
    aware = pd.Timestamp.now(tz="UTC") - datetime.timedelta(hours=2)

    servable = pd.Timestamp(handler._servable_end(aware))
    assert servable.tz is None
    assert servable <= aware.tz_localize(None) + pd.Timedelta(seconds=1)
