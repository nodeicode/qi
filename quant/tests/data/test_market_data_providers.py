"""Provider-neutral market-data datatypes (quotes, chains, books, spreads).

Exercises the canonical shapes and the two provider adapters with fake vendor
clients, so no network or credentials are involved. The tests pin the routing
that makes derivatives usable: Databento futures/options datasets and
symbology, Alpaca's honest capability boundaries, and spread pricing from legs.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd
import pytest

from quant.data import (
    OPTION_CHAIN_COLUMNS,
    ORDER_BOOK_COLUMNS,
    QUOTE_COLUMNS,
    DataCapabilityError,
    Datatype,
    OptionChainQuery,
    SpreadLeg,
    SpreadSpec,
    Subscription,
    compose_spread_quotes,
    get_datasource,
)
from quant.data.data_handler import AlpacaDataHandler, DatabentoDataHandler
from quant.data.market_data import normalize_option_chain_frame, normalize_quote_frame
from quant.data.providers.alpaca import AlpacaMarketDataProvider
from quant.data.providers.databento import DatabentoMarketDataProvider
from quant.instruments import (
    EquityInstrument,
    FutureInstrument,
    OptionInstrument,
    OptionKind,
)


# ---------------------------------------------------------------------------
# fakes
# ---------------------------------------------------------------------------
class _Store:
    def __init__(self, frame: pd.DataFrame) -> None:
        self._frame = frame

    def to_df(self) -> pd.DataFrame:
        return self._frame.copy()


class _FakeTimeseries:
    def __init__(self, responses: dict[str, pd.DataFrame]) -> None:
        self.responses = responses
        self.calls: list[dict] = []

    def get_range(self, **kwargs):
        self.calls.append(kwargs)
        schema = kwargs["schema"]
        return _Store(self.responses[schema])


class _FakeDatabento:
    def __init__(self, responses: dict[str, pd.DataFrame]) -> None:
        self.timeseries = _FakeTimeseries(responses)


def _utc(values: list[str]) -> pd.Series:
    return pd.Series(pd.to_datetime(values, utc=True))


def _db_quotes() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts_event": _utc(["2024-01-02 14:30:00", "2024-01-02 14:31:00"]),
            "instrument_id": [1, 1],
            "bid_px_00": [100.0, 100.5],
            "ask_px_00": [100.2, 100.7],
            "bid_sz_00": [10.0, 11.0],
            "ask_sz_00": [12.0, 13.0],
        }
    )


def _db_book() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts_event": _utc(["2024-01-02 14:30:00"]),
            "instrument_id": [1],
            "bid_px_00": [100.0],
            "bid_sz_00": [10.0],
            "bid_ct_00": [2.0],
            "ask_px_00": [100.2],
            "ask_sz_00": [12.0],
            "ask_ct_00": [3.0],
            "bid_px_01": [99.9],
            "bid_sz_01": [20.0],
            "bid_ct_01": [4.0],
            "ask_px_01": [100.3],
            "ask_sz_01": [22.0],
            "ask_ct_01": [5.0],
        }
    )


def _db_definitions() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts_event": _utc(
                [
                    "2024-01-02 00:00:00",
                    "2024-01-02 00:00:00",
                    "2024-01-02 00:00:00",
                ]
            ),
            "instrument_id": [101, 102, 103],
            "raw_symbol": [
                "SPY240119C00450000",
                "SPY240119P00450000",
                "SPY240216C00460000",
            ],
            "instrument_class": ["C", "P", "C"],
            "underlying": ["SPY", "SPY", "SPY"],
            "expiration": _utc(
                [
                    "2024-01-19 21:00:00",
                    "2024-01-19 21:00:00",
                    "2024-02-16 21:00:00",
                ]
            ),
            "strike_price": [450.0, 450.0, 460.0],
        }
    )


def _db_chain_quotes() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "ts_event": _utc(
                ["2024-01-02 14:30:00", "2024-01-02 14:31:00", "2024-01-02 14:30:00"]
            ),
            "instrument_id": [101, 101, 102],
            "bid_px_00": [5.0, 5.2, 4.0],
            "ask_px_00": [5.4, 5.5, 4.3],
            "bid_sz_00": [10.0, 11.0, 7.0],
            "ask_sz_00": [12.0, 13.0, 8.0],
        }
    )


# ---------------------------------------------------------------------------
# Databento routing + canonical output
# ---------------------------------------------------------------------------
def test_databento_routes_futures_and_options_to_derivative_datasets() -> None:
    provider = DatabentoMarketDataProvider(None)
    future = FutureInstrument(symbol="ES.c.0", venue="CME")
    future_option = OptionInstrument(
        symbol="ESZ5 C5000",
        venue="CME",
        strike=5000.0,
        expiration="2025-12-19",
        option_kind=OptionKind.CALL,
        underlying=future,
    )
    equity_option = OptionInstrument(
        symbol="SPY240119C00450000",
        venue="OPRA",
        strike=450.0,
        expiration="2024-01-19",
        option_kind=OptionKind.CALL,
        underlying=EquityInstrument(symbol="SPY", venue="OPRA"),
    )

    assert provider.dataset_for(future) == "GLBX.MDP3"
    assert provider.stype_for(future) == "continuous"
    assert provider.dataset_for(future_option) == "GLBX.MDP3"
    assert provider.dataset_for(equity_option) == "OPRA.PILLAR"
    assert provider.stype_for(equity_option) == "raw_symbol"


def test_databento_quotes_are_canonical_and_naive_utc() -> None:
    client = _FakeDatabento({"bbo-1s": _db_quotes()})
    provider = DatabentoMarketDataProvider(client)
    instrument = EquityInstrument(symbol="SPY", venue="NASDAQ")

    frame = provider.quotes(instrument, "2024-01-02", "2024-01-03")

    assert list(frame.columns) == list(QUOTE_COLUMNS)
    assert pd.DatetimeIndex(frame.index).tz is None
    assert frame["BidPrice"].iloc[-1] == 100.5
    assert frame["BidSize"].iloc[-1] == 11.0
    assert frame["AskSize"].iloc[-1] == 13.0
    call = client.timeseries.calls[0]
    assert call["dataset"] == "XNAS.ITCH"
    assert call["stype_in"] == "raw_symbol"
    assert call["schema"] == "bbo-1s"


def test_databento_order_book_is_long_rows_per_level() -> None:
    client = _FakeDatabento({"mbp-10": _db_book()})
    provider = DatabentoMarketDataProvider(client)
    instrument = EquityInstrument(symbol="SPY", venue="NASDAQ")

    frame = provider.order_book(instrument, "2024-01-02", "2024-01-03", depth=2)

    assert list(frame.columns) == list(ORDER_BOOK_COLUMNS)
    assert len(frame) == 4
    assert sorted(frame["Side"].unique()) == ["ask", "bid"]
    assert sorted(frame["Level"].unique()) == [0, 1]
    top_bid = frame[(frame["Side"] == "bid") & (frame["Level"] == 0)].iloc[0]
    assert top_bid["Price"] == 100.0
    assert top_bid["Size"] == 10.0
    assert top_bid["OrderCount"] == 2.0
    assert client.timeseries.calls[0]["schema"] == "mbp-10"


def test_databento_depth_beyond_ten_is_rejected() -> None:
    provider = DatabentoMarketDataProvider(_FakeDatabento({}))
    instrument = EquityInstrument(symbol="SPY", venue="NASDAQ")
    with pytest.raises(DataCapabilityError):
        provider.order_book(instrument, "2024-01-02", "2024-01-03", depth=11)


def test_databento_option_chain_joins_definitions_and_quotes() -> None:
    client = _FakeDatabento(
        {"definition": _db_definitions(), "bbo-1s": _db_chain_quotes()}
    )
    provider = DatabentoMarketDataProvider(client)
    underlying = EquityInstrument(symbol="SPY", venue="OPRA")
    query = OptionChainQuery(
        underlying=underlying,
        start="2024-01-02",
        end="2024-01-03",
        option_kind=OptionKind.CALL,
        limit=10,
    )

    frame = provider.option_chain(query)

    assert list(frame.columns) == list(OPTION_CHAIN_COLUMNS)
    assert len(frame) == 2  # calls only
    assert set(frame["OptionType"]) == {"call"}
    first = frame.iloc[0]
    assert first["Symbol"] == "SPY240119C00450000"
    assert first["Expiration"] == "2024-01-19"
    assert first["Strike"] == 450.0
    assert first["BidPrice"] == 5.2  # latest quote for instrument 101
    assert pd.isna(first["ImpliedVolatility"])
    assert client.timeseries.calls[0]["stype_in"] == "parent"
    assert client.timeseries.calls[0]["symbols"] == "SPY.OPT"


# ---------------------------------------------------------------------------
# Alpaca capability boundaries + chain parsing
# ---------------------------------------------------------------------------
class _FakeAlpacaStock:
    def __init__(self) -> None:
        self.quote = SimpleNamespace(
            timestamp=pd.Timestamp("2024-01-02 14:30", tz="UTC"),
            bid_price=100.0,
            ask_price=100.2,
            bid_size=10.0,
            ask_size=12.0,
        )

    def get_stock_quotes(self, request):
        del request
        return {"SPY": [self.quote]}

    def get_stock_latest_quote(self, request):
        del request
        return {"SPY": self.quote}


class _FakeAlpacaOptions:
    def __init__(self) -> None:
        self.quote = SimpleNamespace(
            timestamp=pd.Timestamp("2024-01-02 14:30", tz="UTC"),
            bid_price=5.0,
            ask_price=5.4,
            bid_size=10.0,
            ask_size=12.0,
        )
        self.trade = SimpleNamespace(
            timestamp=pd.Timestamp("2024-01-02 14:29", tz="UTC"),
            price=5.2,
        )
        self.greeks = SimpleNamespace(
            delta=0.51, gamma=0.02, theta=-0.03, vega=0.11, rho=0.01
        )
        self.snapshot = SimpleNamespace(
            symbol="SPY240119C00450000",
            latest_quote=self.quote,
            latest_trade=self.trade,
            greeks=self.greeks,
            implied_volatility=0.2,
            raw_data={"dailyBar": {"v": 1234}},
        )

    def get_option_snapshot(self, request):
        del request
        return {"SPY240119C00450000": self.snapshot}

    def get_option_chain(self, request):
        del request
        return {"SPY240119C00450000": self.snapshot}


def test_alpaca_stock_quotes_are_canonical() -> None:
    provider = AlpacaMarketDataProvider(_FakeAlpacaStock(), _FakeAlpacaOptions())
    instrument = EquityInstrument(symbol="SPY", venue="alpaca")

    frame = provider.quotes(instrument, "2024-01-02", "2024-01-03")

    assert list(frame.columns) == list(QUOTE_COLUMNS)
    assert pd.DatetimeIndex(frame.index).tz is None
    assert frame["AskPrice"].iloc[0] == 100.2


def test_alpaca_option_quotes_require_snapshot_mode() -> None:
    provider = AlpacaMarketDataProvider(_FakeAlpacaStock(), _FakeAlpacaOptions())
    option = OptionInstrument(
        symbol="SPY240119C00450000",
        venue="alpaca",
        strike=450.0,
        expiration="2024-01-19",
        option_kind=OptionKind.CALL,
        underlying=EquityInstrument(symbol="SPY", venue="alpaca"),
    )
    with pytest.raises(DataCapabilityError):
        provider.quotes(option, "2024-01-02", "2024-01-03", latest=False)

    frame = provider.quotes(option, "2024-01-02", "2024-01-03", latest=True)
    assert frame["BidPrice"].iloc[0] == 5.0


def test_alpaca_option_chain_parses_occ_fields() -> None:
    provider = AlpacaMarketDataProvider(_FakeAlpacaStock(), _FakeAlpacaOptions())
    underlying = EquityInstrument(symbol="SPY", venue="alpaca")
    query = OptionChainQuery(underlying=underlying, option_kind=OptionKind.CALL)

    frame = provider.option_chain(query)

    assert list(frame.columns) == list(OPTION_CHAIN_COLUMNS)
    assert len(frame) == 1
    row = frame.iloc[0]
    assert row["Expiration"] == "2024-01-19"
    assert row["Strike"] == 450.0
    assert row["OptionType"] == "call"
    assert row["Volume"] == 1234
    assert row["Delta"] == 0.51
    assert frame["Timestamp"].notna().all()


def test_alpaca_order_book_is_top_of_book_only() -> None:
    provider = AlpacaMarketDataProvider(_FakeAlpacaStock(), _FakeAlpacaOptions())
    instrument = EquityInstrument(symbol="SPY", venue="alpaca")
    with pytest.raises(DataCapabilityError):
        provider.order_book(instrument, "2024-01-02", "2024-01-03", depth=2)

    frame = provider.order_book(instrument, "2024-01-02", "2024-01-03", depth=1)
    assert list(frame.columns) == list(ORDER_BOOK_COLUMNS)
    assert len(frame) == 2
    assert sorted(frame["Side"].unique()) == ["ask", "bid"]


# ---------------------------------------------------------------------------
# spread composition
# ---------------------------------------------------------------------------
def _quote_frame(
    stamps: list[str], bids: list[float], asks: list[float], sizes: list[float]
) -> pd.DataFrame:
    frame = pd.DataFrame(
        {
            "BidPrice": bids,
            "AskPrice": asks,
            "BidSize": sizes,
            "AskSize": sizes,
        },
        index=pd.DatetimeIndex(pd.to_datetime(stamps)),
    )
    return normalize_quote_frame(frame)


def test_spread_prices_from_leg_sides_and_sizes() -> None:
    long_leg = SpreadLeg(EquityInstrument(symbol="SPY", venue="paper"), 1.0, "long")
    short_leg = SpreadLeg(EquityInstrument(symbol="QQQ", venue="paper"), 1.0, "short")
    legs = [
        (long_leg, _quote_frame(["2024-01-02 14:30"], [100.0], [101.0], [10.0])),
        (short_leg, _quote_frame(["2024-01-02 14:30"], [105.0], [106.0], [8.0])),
    ]

    frame = compose_spread_quotes(legs)

    assert frame["BidPrice"].iloc[0] == -6.0  # sell long bid - buy short ask
    assert frame["AskPrice"].iloc[0] == -4.0  # buy long ask - sell short bid
    assert frame["BidSize"].iloc[0] == 8.0
    assert frame["AskSize"].iloc[0] == 8.0


def test_spread_does_not_forward_fill_before_both_legs_print() -> None:
    long_leg = SpreadLeg(EquityInstrument(symbol="SPY", venue="paper"))
    short_leg = SpreadLeg(EquityInstrument(symbol="QQQ", venue="paper"), side="short")
    legs = [
        (long_leg, _quote_frame(["2024-01-02 14:30"], [100.0], [101.0], [10.0])),
        (short_leg, _quote_frame(["2024-01-02 14:31"], [105.0], [106.0], [8.0])),
    ]

    frame = compose_spread_quotes(legs)

    assert len(frame) == 1
    assert frame.index[0] == pd.Timestamp("2024-01-02 14:31")


def test_spread_spec_requires_two_legs() -> None:
    leg = SpreadLeg(EquityInstrument(symbol="SPY", venue="paper"))
    with pytest.raises(ValueError):
        SpreadSpec(symbol="bad", legs=(leg,))


# ---------------------------------------------------------------------------
# handler routing
# ---------------------------------------------------------------------------
class _StubProvider:
    name = "stub"

    def capabilities(self):
        return SimpleNamespace(provider="stub")

    def quotes(self, instrument, start, end, *, feed=None, latest=False):
        del instrument, start, end, feed, latest
        return pd.DataFrame(
            {
                "BidPrice": [1.0],
                "AskPrice": [1.1],
                "BidSize": [2.0],
                "AskSize": [3.0],
            },
            index=pd.DatetimeIndex(["2024-01-02 14:30"]),
        )


def test_handler_dispatches_quotes_subscription_to_provider() -> None:
    handler = AlpacaDataHandler.__new__(AlpacaDataHandler)
    handler.provider = "alpaca"
    handler._market_provider = _StubProvider()
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, datatype=Datatype.QUOTES, cadence="1m")

    frame = handler.get_data(sub, "2024-01-02", "2024-01-03")

    assert list(frame.columns) == list(QUOTE_COLUMNS)
    assert pd.DatetimeIndex(frame.index).tz is None


def test_handler_rejects_spreads_get_data_without_explicit_legs() -> None:
    handler = AlpacaDataHandler.__new__(AlpacaDataHandler)
    handler.provider = "alpaca"
    handler._market_provider = _StubProvider()
    instrument = EquityInstrument(symbol="SPY", venue="paper")
    sub = Subscription(instrument=instrument, datatype=Datatype.SPREADS, cadence="1m")
    with pytest.raises(DataCapabilityError):
        handler.get_data(sub, "2024-01-02", "2024-01-03")


# ---------------------------------------------------------------------------
# session filtering: futures keep extended hours
# ---------------------------------------------------------------------------
def test_futures_finalize_skips_equity_rth_filter() -> None:
    handler = AlpacaDataHandler.__new__(AlpacaDataHandler)
    handler._INTRADAY_INTERVALS = frozenset({"1m", "5m", "15m", "30m", "1h"})
    frame = pd.DataFrame(
        {"Close": [1.0, 2.0]},
        index=pd.DatetimeIndex(
            ["2024-01-02 02:00", "2024-01-02 15:00"], tz="UTC"
        ).tz_localize(None),
    )
    futures = handler._finalize_equity_index(frame, "1m", rth=False)
    equity = handler._finalize_equity_index(frame, "1m", rth=True)
    assert len(futures) == 2
    assert len(equity) == 1


def test_option_chain_normalizer_pins_columns_and_timestamp() -> None:
    frame = pd.DataFrame(
        {
            "Underlying": ["SPY"],
            "Symbol": ["SPY240119C00450000"],
            "Expiration": ["2024-01-19"],
            "Strike": [450.0],
            "OptionType": ["CALL"],
            "BidPrice": [5.0],
            "AskPrice": [5.4],
            "BidSize": [10.0],
            "AskSize": [12.0],
            "LastPrice": [5.2],
            "Volume": [100],
            "OpenInterest": [None],
            "ImpliedVolatility": [0.2],
            "Delta": [0.5],
            "Gamma": [0.1],
            "Theta": [-0.01],
            "Vega": [0.2],
            "Rho": [0.01],
            "Timestamp": [pd.Timestamp("2024-01-02 14:30", tz="UTC")],
        }
    )
    out = normalize_option_chain_frame(frame)
    assert list(out.columns) == list(OPTION_CHAIN_COLUMNS)
    assert out["OptionType"].iloc[0] == "call"
    assert out["Timestamp"].iloc[0].tzinfo is None


class _FakeOptionBarsClient:
    def get_option_bars(self, request):
        del request
        bar = SimpleNamespace(
            timestamp=pd.Timestamp("2024-01-02 14:30", tz="UTC"),
            open=5.0,
            high=5.5,
            low=4.9,
            close=5.2,
            volume=100.0,
        )
        return {"SPY240119C00450000": [bar]}


def test_alpaca_option_bars_use_option_client_and_canonical_shape() -> None:
    handler = AlpacaDataHandler.__new__(AlpacaDataHandler)
    handler.provider = "alpaca"
    handler.option_historical_client = _FakeOptionBarsClient()
    option = OptionInstrument(
        symbol="SPY240119C00450000",
        venue="alpaca",
        strike=450.0,
        expiration="2024-01-19",
        option_kind=OptionKind.CALL,
        underlying=EquityInstrument(symbol="SPY", venue="alpaca"),
    )
    sub = Subscription(instrument=option, datatype=Datatype.BARS, cadence="1m")

    frame = handler.get_data(sub, "2024-01-02", "2024-01-03")

    assert list(frame.columns) == ["Open", "High", "Low", "Close", "Volume"]
    assert pd.DatetimeIndex(frame.index).tz is None
    assert frame["Close"].iloc[0] == 5.2


def test_databento_handler_selects_databento_provider(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("DATABENTO_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_API_SECRET", "test-secret")
    with (
        patch("quant.data.data_handler.StockHistoricalDataClient"),
        patch("quant.data.data_handler.OptionHistoricalDataClient"),
        patch("quant.data.data_handler.db.Historical"),
    ):
        handler = DatabentoDataHandler(cache_dir=str(tmp_path))
    assert handler.provider == "databento"
    assert isinstance(handler._market_provider, DatabentoMarketDataProvider)
    assert handler.capabilities().provider == "databento"


def test_registry_resolves_databento_by_name(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("DATABENTO_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_API_KEY", "test-key")
    monkeypatch.setenv("ALPACA_API_SECRET", "test-secret")
    with (
        patch("quant.data.data_handler.StockHistoricalDataClient"),
        patch("quant.data.data_handler.OptionHistoricalDataClient"),
        patch("quant.data.data_handler.db.Historical"),
    ):
        handler = get_datasource("databento", cache_dir=str(tmp_path))
    assert isinstance(handler, DatabentoDataHandler)
