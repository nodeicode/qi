"""Backtest option fills price from an injected quote surface, never the underlying."""

from __future__ import annotations

import pandas as pd
import pytest

from quant.data.quotes import QUOTE_COLUMNS, empty_quote_frame
from quant.instruments import EquityInstrument, OptionInstrument, OptionKind
from quant.order import make_order
from quant.portfolio import Portfolio
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue.backtest import BacktestExecutionClient

_UNDERLYING = EquityInstrument(symbol="SPY", venue="backtest", multiplier=1.0)
_LEG = OptionInstrument(
    symbol="C500",
    venue="backtest",
    underlying=_UNDERLYING,
    strike=500.0,
    expiration="2026-01-05",
    option_kind=OptionKind.CALL,
    multiplier=100.0,
)


def _config() -> BaseStrategyConfig:
    return BaseStrategyConfig(
        PRE_LOAD_DAYS=5,
        INITIAL_CAPITAL=100_000.0,
        MAX_CONCURRENT_POSITIONS=1,
        STOP_LOSS_PERCENT=0.05,
        TAKE_PROFIT_PERCENT=-1.0,
        USE_TRAIL_LOSS=False,
        MAX_HOLDING_MINUTES=60,
        MIN_SIGNAL_CONFIDENCE=0.0,
        BASE_SLIPPAGE_FACTOR=0.0,
        DATA_DELAY=0,
        venue="backtest",
    )


def _bars() -> pd.DataFrame:
    idx = pd.date_range("2026-01-05 14:30", periods=4, freq="15min")
    return pd.DataFrame(
        {"Open": 1.0, "High": 1.0, "Low": 1.0, "Close": 500.0, "Volume": 1.0},
        index=idx,
    )


class _Source:
    def __init__(self, bid: float, ask: float) -> None:
        self.bid, self.ask = bid, ask

    def resolve(self, instrument, asof):
        del instrument, asof
        return pd.DataFrame(
            [
                {
                    "bid": self.bid,
                    "ask": self.ask,
                    "mid": (self.bid + self.ask) / 2.0,
                    "timestamp": pd.Timestamp("2026-01-05 14:00", tz="UTC"),
                }
            ],
            columns=pd.Index(list(QUOTE_COLUMNS)),
        )


class _Empty:
    def resolve(self, instrument, asof):
        del instrument, asof
        return empty_quote_frame()


def _client(source, portfolio=None) -> BacktestExecutionClient:
    return BacktestExecutionClient(
        config=_config(),
        df_manage=_bars(),
        portfolio=portfolio or Portfolio(starting_equity=100_000.0),
        quote_source=source,
    )


def test_option_fill_uses_the_quote_mid_not_the_underlying_close() -> None:
    pf = Portfolio(starting_equity=100_000.0)
    client = _client(_Source(bid=1.0, ask=1.2), pf)
    order = make_order(_LEG, "BUY", 1, strategy="test")
    fill = client.submit(order, now=pd.Timestamp("2026-01-05 14:30"), cadence="15m")
    assert fill is not None
    assert fill.price == pytest.approx(1.1)
    pos = pf.position("backtest", "C500")
    assert pos is not None and pos.avg_price == pytest.approx(1.1)


def test_option_fill_aborts_when_the_quote_is_missing() -> None:
    client = _client(_Empty())
    order = make_order(_LEG, "BUY", 1, strategy="test")
    assert (
        client.submit(order, now=pd.Timestamp("2026-01-05 14:30"), cadence="15m")
        is None
    )


def test_order_addon_data_reaches_the_fill_and_position() -> None:
    pf = Portfolio(starting_equity=100_000.0)
    client = BacktestExecutionClient(price_source=lambda _o: 100.0, portfolio=pf)
    order = make_order(
        EquityInstrument(symbol="SPY", venue="backtest", multiplier=1.0),
        "BUY",
        1,
        strategy="test",
    )
    order = type(order)(
        side=order.side,
        quantity=order.quantity,
        instrument=order.instrument,
        strategy=order.strategy,
        addon_data={"group_tag": "g1", "role": "sc"},
    )
    assert client.submit(order) is not None
    pos = pf.position("backtest", "SPY")
    assert pos is not None and pos.addon_data["group_tag"] == "g1"


def test_apply_fill_keys_off_the_fill_instrument() -> None:
    """A combo producer may fill a leg different from the order's primary one."""
    pf = Portfolio(starting_equity=100_000.0)
    client = BacktestExecutionClient(price_source=lambda _o: 100.0, portfolio=pf)
    primary = EquityInstrument(symbol="PRIMARY", venue="backtest", multiplier=1.0)
    other = EquityInstrument(symbol="LEG2", venue="backtest", multiplier=1.0)
    order = make_order(primary, "BUY", 1, strategy="test")
    from quant.portfolio import Fill, Side

    fill = Fill(
        venue="backtest",
        symbol="LEG2",
        side=Side.BUY,
        qty=1,
        price=1.0,
        instrument=other,
    )
    client._apply_fill(order, fill)
    assert pf.position("backtest", "LEG2") is not None
    assert pf.position("backtest", "PRIMARY") is None


def test_a_multi_leg_order_is_refused_rather_than_partially_filled() -> None:
    client = BacktestExecutionClient(price_source=lambda _o: 100.0)
    order = make_order(_LEG, "BUY", 1, strategy="test")
    combo = type(order)(
        side=order.side,
        quantity=order.quantity,
        instrument=order.instrument,
        strategy=order.strategy,
        addon_data={"legs": [{"symbol": "C500"}]},
    )
    assert client.submit(combo) is None
