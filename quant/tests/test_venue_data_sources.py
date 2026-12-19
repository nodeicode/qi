"""Venue data-source registration: one service, every datatype it declares."""

from __future__ import annotations

import pandas as pd

from quant.data.subscription import Datatype, Subscription
from quant.instruments import EquityInstrument
from quant.venue.base import BaseVenue


class _Service:
    """A data service that declares the datatypes it can answer."""

    datatypes = (Datatype.BARS, "quotes")

    def __init__(self) -> None:
        self.reads: list[str] = []

    def get_data(self, subscription, start, end, *, use_cache=True, adjustment=None):
        del start, end, use_cache, adjustment
        self.reads.append(str(subscription.datatype))
        return pd.DataFrame()


def test_one_source_is_registered_under_all_its_datatypes() -> None:
    venue = BaseVenue()
    service = _Service()
    venue.add_data_source(service)
    assert venue.data_source is service
    venue.get_data(
        Subscription(EquityInstrument("SPY", "backtest"), Datatype.BARS, "15m"), 0, 1
    )
    assert service.reads == ["bars"]


def test_explicit_datatype_spelling_still_works() -> None:
    venue = BaseVenue()
    service = _Service()
    venue.add_data_source(Datatype.BARS, service)
    assert venue.data_source is service


def test_a_service_without_declared_datatypes_requires_a_key() -> None:
    venue = BaseVenue()

    class _Bare:
        def get_data(self, *args, **kwargs):  # pragma: no cover - never called
            return pd.DataFrame()

    try:
        venue.add_data_source(_Bare())
    except ValueError as exc:
        assert "datatypes" in str(exc)
    else:  # pragma: no cover - the guard must fire
        raise AssertionError("a source with no datatypes must be rejected")
