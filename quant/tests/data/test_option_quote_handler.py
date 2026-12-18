"""The option-quote cache served through the standard data seam.

An option quote subscription must be fulfillable by a registered data source
exactly like a bars subscription, so ``venue.get_data`` — the one read the engine
and strategies share — works for quotes without any datatype-specific code in
``quant.core``. These tests pin that surface and the invariant that matters most
for parity: the handler's window is the same rows the fill path resolves, so a
decision and a fill can never read different quotes for the same contract.
"""

from __future__ import annotations

import pandas as pd
import pytest

from quant.data import Datatype, Subscription
from quant.data.options import (
    _QUOTE_ROW_COLUMNS,
    OptionBarQuoteHandler,
    OptionBarQuoteSource,
)
from quant.instruments import EquityInstrument, OptionInstrument, OptionKind
from quant.venue.backtest import BacktestVenue


def _leg(strike: float = 100.0, expiration: str = "2024-01-03") -> OptionInstrument:
    return OptionInstrument(
        symbol=f"C{int(strike)}",
        venue="backtest",
        underlying=EquityInstrument(symbol="SPY", venue="backtest"),
        strike=strike,
        expiration=expiration,
        option_kind=OptionKind.CALL,
    )


class _StubHandlerBarSource:
    """A bars source, so the venue proves it dispatches by datatype alone."""

    def get_data(self, subscription, start, end, *, use_cache=True, adjustment=None):
        return pd.DataFrame(
            {
                "Open": [1.0],
                "High": [1.0],
                "Low": [1.0],
                "Close": [1.0],
                "Volume": [1.0],
            },
            index=pd.DatetimeIndex([pd.Timestamp("2024-01-03 15:45")]),
        )


@pytest.fixture()
def handler(tmp_path):
    """A handler over a two-row-per-day synthetic cache written through the API."""
    from quant.data.cache import ArrowIpcCache, CacheKey, SimpleDatasetSpec

    cache = ArrowIpcCache(str(tmp_path / "options"))
    leg = _leg()
    key = CacheKey.build(
        dataset="option_bars",
        provider="market",
        asset_class="option",
        instrument={
            "ticker": "SPY",
            "expiration": leg.expiration,
            "option_type": "CALL",
            "strike": leg.strike,
        },
        interval="cbbo-1m",
    )
    stamps = pd.to_datetime(
        ["2024-01-03T14:45Z", "2024-01-03T15:00Z", "2024-01-03T15:15Z"]
    )
    table = pd.DataFrame(
        {
            "timestamp": stamps,
            "bid": [1.0, 1.1, 1.2],
            "ask": [1.4, 1.5, 1.6],
            "mid": [1.2, 1.3, 1.4],
        }
    )
    import pyarrow as pa

    cache.commit_timeseries(
        key,
        SimpleDatasetSpec(
            name="option_bars",
            timestamp_column="timestamp",
            identity_columns=("timestamp",),
            required_columns=("timestamp", "bid", "ask"),
        ),
        pa.Table.from_pandas(table, preserve_index=False),
        [(stamps[0], stamps[-1])],
    )
    return OptionBarQuoteHandler(str(tmp_path / "options"), intervals=("cbbo-1m",))


def test_quote_subscription_is_fulfilled_like_bars(handler):
    """A quote subscription reads through ``DataSourceProtocol.get_data``."""
    sub = Subscription(instrument=_leg(), datatype=Datatype.QUOTES, cadence="1m")
    frame = handler.get_data(
        sub, pd.Timestamp("2024-01-03T14:50Z"), pd.Timestamp("2024-01-03T15:05Z")
    )
    assert tuple(frame.columns) == _QUOTE_ROW_COLUMNS
    assert len(frame) == 1
    assert frame["mid"].iloc[0] == pytest.approx(1.3)


def test_handler_window_matches_the_fill_path(handler):
    """The served window is exactly the rows ``resolve`` hands the fill path."""
    leg = _leg()
    start, end = pd.Timestamp("2024-01-03T14:45Z"), pd.Timestamp("2024-01-03T15:15Z")
    served = handler.get_data(
        Subscription(instrument=leg, datatype=Datatype.QUOTES, cadence="1m"), start, end
    )
    resolved = handler.source.resolve(leg, end)
    assert served["mid"].tolist() == resolved["mid"].tolist()
    # ...and the entry sides agree at each stamp.
    for stamp in served["timestamp"]:
        row = handler.source.frame_between(leg, stamp, stamp)
        assert row["mid"].tolist() == [
            served[served["timestamp"] == stamp]["mid"].iloc[0]
        ]


def test_venue_dispatches_quote_and_bar_subscriptions_to_their_own_sources(handler):
    """Two datatypes, two sources, one ``venue.get_data`` read — no core edit."""
    venue = BacktestVenue(data_source=_StubHandlerBarSource())
    venue.add_data_source(Datatype.QUOTES, handler)
    quote_sub = Subscription(instrument=_leg(), datatype=Datatype.QUOTES, cadence="1m")
    bar_sub = Subscription(
        instrument=EquityInstrument(symbol="SPY", venue="backtest"),
        datatype=Datatype.BARS,
        cadence="15m",
    )
    quotes = venue.get_data(
        quote_sub, pd.Timestamp("2024-01-03T14:45Z"), pd.Timestamp("2024-01-03T15:15Z")
    )
    bars = venue.get_data(
        bar_sub, pd.Timestamp("2024-01-03T14:45Z"), pd.Timestamp("2024-01-03T15:15Z")
    )
    assert list(quotes.columns) == list(_QUOTE_ROW_COLUMNS)
    assert list(bars.columns) == ["Open", "High", "Low", "Close", "Volume"]


def test_unserved_datatype_still_fails_loudly(handler):
    """A venue with no source for a datatype raises rather than reading nothing."""
    venue = BacktestVenue(data_source=_StubHandlerBarSource())
    sub = Subscription(instrument=_leg(), datatype=Datatype.QUOTES, cadence="1m")
    with pytest.raises(ValueError, match="no data source for datatype"):
        venue.get_data(
            sub, pd.Timestamp("2024-01-03T14:45Z"), pd.Timestamp("2024-01-03T15:15Z")
        )


def test_repeated_lookups_are_served_from_one_read(handler):
    """A second window for the same contract does not re-read the cache."""
    leg = _leg()
    source: OptionBarQuoteSource = handler.source
    handler.get_data(
        Subscription(instrument=leg, datatype=Datatype.QUOTES, cadence="1m"),
        pd.Timestamp("2024-01-03T14:45Z"),
        pd.Timestamp("2024-01-03T15:15Z"),
    )
    reads = len(source._frames)
    handler.get_data(
        Subscription(instrument=leg, datatype=Datatype.QUOTES, cadence="1m"),
        pd.Timestamp("2024-01-03T15:00Z"),
        pd.Timestamp("2024-01-03T15:15Z"),
    )
    assert len(source._frames) == reads


def test_handler_rejects_a_non_option_instrument(handler):
    """The quote surface is option legs only; an equity subscription is a bug."""
    sub = Subscription(
        instrument=EquityInstrument(symbol="SPY", venue="backtest"),
        datatype=Datatype.QUOTES,
        cadence="1m",
    )
    with pytest.raises(ValueError, match="option-quote subscriptions only"):
        handler.get_data(sub, "2024-01-03", "2024-01-04")
