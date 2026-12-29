"""Fill pricing: the market at the fill instant, bars only as a logged fallback.

A bar is the series a strategy analyses, not an offer. The backtest execution
client prices a fill from the market price available at the fill clock — the
host-injected ``price_at`` tape (a recorded quote/trade series, a test double)
— and falls back to a bar price only when no tape was injected or the tape has
nothing at that instant. Each of those paths is exercised here, plus the
daily-cadence session rule (the fill clock is the session open, so the fill
prices that session's ``Open``), the forward move over a session with no bar,
and the refusal that is logged instead of a silent ``None``.
"""

from __future__ import annotations

import logging

import pandas as pd
import pytest

from quant.instruments import EquityInstrument
from quant.order import OrderPriceType, make_order
from quant.portfolio import Portfolio, Side
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue.backtest import BacktestExecutionClient

SYMBOL = "SPY"


def _instrument() -> EquityInstrument:
    return EquityInstrument(symbol=SYMBOL, venue="backtest")


def _config(*, slippage: float = 0.0) -> BaseStrategyConfig:
    """A strategy config whose only fill knob under test is slippage."""
    return BaseStrategyConfig(
        PRE_LOAD_DAYS=5,
        INITIAL_CAPITAL=100_000.0,
        MAX_CONCURRENT_POSITIONS=1,
        STOP_LOSS_PERCENT=0.05,
        TAKE_PROFIT_PERCENT=-1.0,
        USE_TRAIL_LOSS=False,
        MAX_HOLDING_MINUTES=60 * 24 * 30,
        MIN_SIGNAL_CONFIDENCE=0.0,
        BASE_SLIPPAGE_FACTOR=slippage,
    )


def _client(**kwargs) -> BacktestExecutionClient:
    """A client writing into a fresh portfolio (so a fill is actually applied)."""
    kwargs.setdefault("portfolio", Portfolio(starting_equity=100_000.0))
    return BacktestExecutionClient(**kwargs)


def _bars(rows: dict[str, dict[str, float]]) -> pd.DataFrame:
    """Build a bar frame from ``{session: {column: value}}``."""
    index = pd.to_datetime(list(rows))
    frame = pd.DataFrame(list(rows.values()), index=index)
    frame.index.name = None
    return frame


def _daily_frame() -> pd.DataFrame:
    """A daily series with one session missing (2024-01-04 is a closure).

    Every ``Open`` is unique, so a fill price identifies the bar it came from.
    """
    return _bars(
        {
            "2024-01-02": {"Open": 10.0, "Close": 11.0},
            "2024-01-03": {"Open": 20.0, "Close": 21.0},
            "2024-01-05": {"Open": 30.0, "Close": 31.0},
            "2024-01-08": {"Open": 40.0, "Close": 41.0},
        }
    )


def _hourly_frame() -> pd.DataFrame:
    return _bars(
        {
            "2024-01-02 13:00": {"Close": 100.0},
            "2024-01-02 14:00": {"Close": 101.0},
            "2024-01-02 15:00": {"Close": 102.0},
        }
    )


class TestInjectedMarketPrice:
    """The injected tape prices the fill; bars are not consulted."""

    def test_buy_fills_at_tape_price_plus_entry_slippage(self) -> None:
        quotes: list[tuple] = []

        def price_at(instrument, at, side):
            quotes.append((instrument.symbol, at, side))
            return 500.0

        client = _client(
            config=_config(slippage=0.001),
            df_manage=_hourly_frame(),
            price_at=price_at,
        )
        fill = client.submit(
            make_order(_instrument(), Side.BUY, 2, strategy="pricing"),
            now=pd.Timestamp("2024-01-02 13:00"),
            cadence="1h",
        )

        assert quotes == [(SYMBOL, pd.Timestamp("2024-01-02 14:00"), "buy")]
        assert fill is not None
        # Entry slippage lifts a BUY above the quoted market price; the bar
        # close (101.0) never enters the fill.
        assert fill.price == pytest.approx(500.5)
        assert fill.timestamp == pd.Timestamp("2024-01-02 14:00")

    def test_sell_fills_at_tape_price_minus_entry_slippage(self) -> None:
        sides: list[str] = []

        def price_at(_instrument, _at, side):
            sides.append(side)
            return 500.0

        client = _client(
            config=_config(slippage=0.001), df_manage=_hourly_frame(), price_at=price_at
        )
        fill = client.submit(
            make_order(_instrument(), Side.SELL, 2, strategy="pricing"),
            now=pd.Timestamp("2024-01-02 13:00"),
            cadence="1h",
        )

        assert sides == ["sell"]
        assert fill is not None
        # The same entry-side slippage pushes a SELL below the quoted price.
        assert fill.price == pytest.approx(499.5)

    def test_crossed_limit_is_still_rejected_over_a_tape_price(self) -> None:
        client = _client(
            config=_config(),
            df_manage=_hourly_frame(),
            price_at=lambda _i, _at, _side: 500.0,
        )
        order = make_order(
            _instrument(),
            Side.BUY,
            2,
            price=450.0,
            price_type=OrderPriceType.LIMIT,
            strategy="pricing",
        )

        fill = client.submit(order, now=pd.Timestamp("2024-01-02 13:00"), cadence="1h")

        assert fill is None
        assert client.trade_log == []


class TestBarFallback:
    """No tape price at the fill instant: the bar price stands in, and says so."""

    def test_tape_without_that_instant_prices_the_intraday_bar(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = _client(
            config=_config(),
            df_manage=_hourly_frame(),
            price_at=lambda _i, _at, _side: None,
        )

        with caplog.at_level(logging.DEBUG):
            fill = client.submit(
                make_order(_instrument(), Side.BUY, 2, strategy="pricing"),
                now=pd.Timestamp("2024-01-02 13:00"),
                cadence="1h",
            )

        # The fill clock is 14:00, so the 14:00 bar prices it (not the 13:00 bar).
        assert fill is not None and fill.price == pytest.approx(101.0)
        assert "pricing the fill from bars" in caplog.text

    def test_daily_fill_prices_the_fill_sessions_open(self) -> None:
        client = _client(config=_config(), df_manage=_daily_frame())

        # A decision on the 2024-01-02 bar fills at the 2024-01-03 session open,
        # so its ``Open`` is the first tradable price of that session.
        fill = client.submit(
            make_order(_instrument(), Side.BUY, 2, strategy="pricing"),
            now=pd.Timestamp("2024-01-02"),
            cadence="1d",
        )

        assert fill is not None
        assert fill.price == pytest.approx(20.0)
        assert fill.timestamp == pd.Timestamp("2024-01-03 14:30")

    def test_session_without_a_bar_moves_the_fill_forward(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = _client(config=_config(), df_manage=_daily_frame())

        with caplog.at_level(logging.DEBUG):
            # 2024-01-04 is a closure in the series, so the fill lands on the
            # next bar that exists instead of vanishing.
            fill = client.submit(
                make_order(_instrument(), Side.BUY, 2, strategy="pricing"),
                now=pd.Timestamp("2024-01-03"),
                cadence="1d",
            )

        assert fill is not None and fill.price == pytest.approx(30.0)
        assert "moves forward" in caplog.text

    def test_run_edge_order_is_not_dropped(self) -> None:
        """An order whose fill session is the frame's last bar still fills.

        The frame's right edge trails the run: the last settled bar is
        2024-01-08, so an order from the 2024-01-05 decision fills at that last
        session's open. Searching for the first bar at/after the clock would
        find nothing past the frame and drop the order silently.
        """
        client = _client(config=_config(), df_manage=_daily_frame())

        fill = client.submit(
            make_order(_instrument(), Side.BUY, 2, strategy="pricing"),
            now=pd.Timestamp("2024-01-05"),
            cadence="1d",
        )

        assert fill is not None and fill.price == pytest.approx(40.0)
        assert client.portfolio is not None
        position = client.portfolio.position("backtest", SYMBOL)
        assert position is not None and position.qty == 2


class TestUnpricedRefusal:
    """A fill neither path can price is refused loudly, never silently."""

    def test_no_tape_and_no_bars_warns_with_the_run_facts(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = _client(config=_config())

        with caplog.at_level(logging.WARNING):
            fill = client.submit(
                make_order(_instrument(), Side.BUY, 2, strategy="pricing"),
                now=pd.Timestamp("2024-01-02"),
                cadence="1d",
            )

        assert fill is None
        warning = next(r for r in caplog.records if r.levelno == logging.WARNING)
        message = warning.getMessage()
        assert "pricing" in message  # the order's strategy
        assert SYMBOL in message  # the instrument
        assert "2024-01-03 14:30" in message  # the fill clock
        assert "cadence 1d" in message
        assert "price_at not injected" in message

    def test_injected_tape_with_nothing_is_named_in_the_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = _client(
            config=_config(),
            price_at=lambda _i, _at, _side: None,
        )

        with caplog.at_level(logging.WARNING):
            fill = client.submit(
                make_order(_instrument(), Side.BUY, 2, strategy="pricing"),
                now=pd.Timestamp("2024-01-02"),
                cadence="1d",
            )

        assert fill is None
        assert "price_at injected" in caplog.text


class TestPricingPathLog:
    """One INFO line per client says which seam prices the run's fills."""

    def _info_messages(self, caplog: pytest.LogCaptureFixture) -> list[str]:
        return [r.getMessage() for r in caplog.records if r.levelno == logging.INFO]

    def test_names_the_bar_approximation_once_per_client(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = _client(config=_config(), df_manage=_hourly_frame())

        with caplog.at_level(logging.INFO):
            for _ in range(2):
                client.submit(
                    make_order(_instrument(), Side.BUY, 1, strategy="pricing"),
                    now=pd.Timestamp("2024-01-02 13:00"),
                    cadence="1h",
                )

        messages = self._info_messages(caplog)
        assert len(messages) == 1
        assert "bar approximation" in messages[0]

    def test_names_the_injected_tape_once_per_client(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = _client(
            config=_config(),
            df_manage=_hourly_frame(),
            price_at=lambda _i, _at, _side: 101.0,
        )

        with caplog.at_level(logging.INFO):
            for _ in range(2):
                client.submit(
                    make_order(_instrument(), Side.BUY, 1, strategy="pricing"),
                    now=pd.Timestamp("2024-01-02 13:00"),
                    cadence="1h",
                )

        messages = self._info_messages(caplog)
        assert len(messages) == 1
        assert "price_at market tape" in messages[0]
