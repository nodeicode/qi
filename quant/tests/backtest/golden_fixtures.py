"""Deterministic synthetic fixtures for the golden backtest regression.

The golden harness (``test_golden_regression.py``) freezes end-to-end
``Backtester.run_backtest`` output over this fixture and proves the
strategy-driven path (fetch → author body → backtest venue) is deterministic
and reproducible. No network, no real strategy — the fixture is built from
scratch so the same bars drive the equity path today and the futures path
later.

The strategy here reads its daily ``1d`` bars from ``self.bars`` — the handler
the backtester injects at construction through ``strategy_build``: it BUYs on
every N-th served bar and exits via the max-hold risk rule after
``manage_after_days`` calendar days.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

import numpy as np
import pandas as pd

from quant.core import Delivered, StrategyBase
from quant.instruments import EquityInstrument
from quant.order import Order, make_order
from quant.portfolio import Side
from quant.strategies.risk import exit_risk_hit
from quant.strategies.sizing import size_equity_lot
from quant.utils.time import closed_bar_asof

# Discovery window for the deterministic decision grid (see
# example_equity/strategy.py for why a fixed wide probe is safe).
_PROBE_START = pd.Timestamp("2000-01-01")
_PROBE_END = pd.Timestamp("2030-12-31")
_CADENCE = "1d"

TICKER = "TEST"
START_DATE = "2024-01-02"
END_DATE = "2024-02-29"
PRELOAD = 5  # calendar days before START_DATE (the run's preload_days knob)


class FakeDataHandler:
    """Serves deterministic daily OHLCV bars for any (ticker/start/end/interval).

    ``adjustment`` is accepted for ``DataHandlerProtocol`` parity and ignored
    (the synthetic series needs no adjustment). Bars are tz-naive UTC-wall
    midnight, matching the backtest bar-clock contract.
    """

    def __init__(self, days: int = 60):
        idx = pd.date_range("2023-12-15", periods=days, freq="B")
        rng_close = 100.0 + np.arange(len(idx), dtype=float) * 0.5
        df = pd.DataFrame(
            {
                "Open": rng_close - 0.5,
                "High": rng_close + 1.0,
                "Low": rng_close - 1.0,
                "Close": rng_close,
                "Volume": [1_000_000] * len(idx),
            },
            index=idx,
        )
        self._df = df

    def get_data(self, instrument, kind, cadence, start, end, use_cache=True):
        del instrument, kind, cadence, use_cache
        s = pd.Timestamp(start)
        e = pd.Timestamp(end)
        return self._df.loc[(self._df.index >= s) & (self._df.index <= e)].copy()


@dataclass
class GoldenConfig:
    """The golden fixture strategy's own config.

    A strategy owns its config, so this fixture declares the class it reads
    instead of borrowing the reference strategy's. The driver takes no config:
    a run copies these values onto ``Backtester`` as ``initial_capital`` /
    ``preload_days`` / ``data_delay`` / ``slippage``.
    """

    PRE_LOAD_DAYS: int = PRELOAD
    INITIAL_CAPITAL: float = 10_000.0
    MAX_CONCURRENT_POSITIONS: int = 2
    STOP_LOSS_PERCENT: float = 0.30
    TAKE_PROFIT_PERCENT: float = -1.0
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 43_200
    MIN_SIGNAL_CONFIDENCE: float = 0.5
    BASE_SLIPPAGE_FACTOR: float = 0.0
    DATA_DELAY: int = 0
    BARS_LOOKBACK_DAYS: int = 120
    instruments: list = field(
        default_factory=lambda: [EquityInstrument(symbol=TICKER, venue="backtest")]
    )
    venue: str = "backtest"


class GoldenEquityStrategy(StrategyBase):
    """Deterministic strategy: BUY every N-th bar, max-hold exit."""

    name: ClassVar[str] = "golden_equity"
    venue: ClassVar[str] = "backtest"

    def __init__(
        self,
        config: GoldenConfig | None = None,
        *,
        bars: Any = None,
        n: int = 7,
        manage_after_days: int = 5,
    ):
        self.config = config or make_config()
        self.instruments = list(self.config.instruments)
        # Max-hold exit = ``manage_after_days`` calendar days (deterministic).
        self.config.MAX_HOLDING_MINUTES = max(1, int(manage_after_days) * 24 * 60)
        self._n = max(1, int(n))
        # The bar handler the run injects at construction — this strategy's own
        # attribute; the base class carries no data slot.
        self.bars: Any = bars
        super().__init__()

    async def fetch(self, venue, *, stop=None, run_start=None):
        """Yield one ``Delivered`` per closed daily bar, read from ``self.bars``.

        The served ``(TEST, bars, 1d)`` bar-open grid is walked in order and
        each tick pulls the ``BARS_LOOKBACK_DAYS`` trailing window as of that
        tick, exactly the closed-bar shape the deterministic backtest served
        per bar. A backtest bounds the grid at ``run_start``; live reacts to
        bars as they close.
        """
        source = self.bars
        if source is None:
            raise RuntimeError(
                f"strategy {self.name!r} reads daily bars but was constructed "
                "without a bar handler; build it with bars=<handler>"
            )
        instrument = self.config.instruments[0]
        grid = source.get_data(instrument, "bars", _CADENCE, _PROBE_START, _PROBE_END)
        if grid is None or grid.empty:
            return
        lookback = pd.Timedelta(days=self.config.BARS_LOOKBACK_DAYS)
        at_least = (
            pd.Timestamp(run_start) if run_start is not None else grid.index.min()
        )
        for ts in grid.sort_index().index:
            if ts < at_least:
                continue
            closed = closed_bar_asof(ts, _CADENCE)
            window = source.get_data(
                instrument, "bars", _CADENCE, closed - lookback, closed
            )
            yield Delivered(window, ts, _CADENCE)

    def decide(self, data, portfolio) -> list[Order]:
        bars = data
        # Typed decision seam: an empty frame means no bars yet, never None.
        if bars.empty:
            return []
        now = bars.index[-1]
        close = float(bars["Close"].iloc[-1])
        out: list[Order] = []

        # Manage pass — the folded exit evaluation (legacy manage_trade role):
        # an exit is an opposite-side order at the open qty, reason on ``tag``.
        for pos in portfolio.open_positions(self.name):
            if not exit_risk_hit(pos, self.config, spot=close, at=now):
                continue
            side = Side.SELL if pos.direction > 0 else Side.BUY
            out.append(
                make_order(
                    self.instruments[0],
                    side,
                    pos.qty,
                    strategy=self.name,
                    tag="max hold",
                )
            )

        # Signal pass — BUY every N-th served bar, sized on the instrument lot.
        if (
            len(bars) % self._n == 0
            and len(portfolio.open_positions(self.name))
            < self.config.MAX_CONCURRENT_POSITIONS
        ):
            qty = size_equity_lot(
                portfolio,
                close,
                instrument=self.instruments[0],
                buying_power_fraction=0.1,
            )
            if qty > 0:
                out.append(
                    make_order(self.instruments[0], Side.BUY, qty, strategy=self.name)
                )
        return out


def make_config(**overrides) -> GoldenConfig:
    """This fixture strategy's own config (its risk fields + declarations).

    The driver takes no config: a run that wants these values passes them to
    ``Backtester`` as ``initial_capital`` / ``preload_days`` / ``data_delay`` /
    ``slippage``.
    """
    cfg = GoldenConfig(
        PRE_LOAD_DAYS=PRELOAD,
        INITIAL_CAPITAL=10_000.0,
        MAX_CONCURRENT_POSITIONS=2,
        STOP_LOSS_PERCENT=0.30,
        TAKE_PROFIT_PERCENT=-1.0,  # disabled sentinel
        USE_TRAIL_LOSS=False,
        MAX_HOLDING_MINUTES=43_200,  # 30 days default (overridden per strategy)
        MIN_SIGNAL_CONFIDENCE=0.5,
        BASE_SLIPPAGE_FACTOR=0.0,
        DATA_DELAY=0,
        instruments=[EquityInstrument(symbol=TICKER, venue="backtest")],
        venue="backtest",
    )
    for key, value in overrides.items():
        setattr(cfg, key, value)
    return cfg
