"""example_equity — the public reference strategy (strategy-driven).

A deliberately simple moving-average crossover on the equity close. It exists
to (a) make the runnable pipeline work out-of-the-box without any private
alpha, and (b) act as the canonical example for ``docs/extensibility.md`` (the
add-a-strategy recipe). It is **not** tuned for profitability — it is a
harness, not an edge.

It is written against the strategy-driven surface: ``fetch`` is the strategy's
own data entry (it awaits the ``1h`` decision feed of its injected ``self.data``
handler, yielding one ``Delivered`` frame per settled bar) and
``decide(data, portfolio)`` is the single author body, which BOTH evaluates the
portfolio's open positions for exits and generates entries. The MA windows stay
the legacy 10/30 and the entry sizing keeps the ~0.95 buying-power fraction so
the entry decision sequence is stable over the shipped synthetic fixture —
sized on the instrument (lot/price precision) against the injected, read-only
portfolio.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import ClassVar

import pandas as pd

from quant.core import Delivered, StrategyBase
from quant.instruments import EquityInstrument
from quant.order import Order, make_order
from quant.portfolio import Side
from quant.strategies.risk import exit_risk_hit
from quant.strategies.sizing import size_equity_lot
from quant.utils.strategy_config import BaseStrategyConfig

_SYMBOL = "SPY"
_CADENCE = "1h"


def _equity_instrument() -> EquityInstrument:
    """The single traded equity instrument (venue ``backtest`` by default)."""
    return EquityInstrument(
        symbol=_SYMBOL,
        venue="backtest",
        price_precision=2,
        lot_size=1,
    )


def _default_instruments():
    return [_equity_instrument()]


@dataclass
class ExampleEquityConfig(BaseStrategyConfig):
    """Equity MA-cross configuration (framework risk fields + declarations).

    The framework risk/execution fields (``STOP_LOSS_PERCENT`` /
    ``TAKE_PROFIT_PERCENT`` / ``MAX_HOLDING_MINUTES`` / ``MAX_CONCURRENT_POSITIONS`` /
    ``INITIAL_CAPITAL`` / ``PRE_LOAD_DAYS``) are read by the author body to
    size entries and gate exits; ``fast_window`` / ``slow_window`` are the MA
    crossover windows (legacy 10/30); ``buying_power_fraction`` is the entry
    share of the portfolio's buying power (legacy 0.95).
    """

    PRE_LOAD_DAYS: int = 60
    INITIAL_CAPITAL: float = 100_000.0
    MAX_CONCURRENT_POSITIONS: int = 1

    STOP_LOSS_PERCENT: float = 0.05
    TAKE_PROFIT_PERCENT: float = -1.0  # disabled sentinel
    USE_TRAIL_LOSS: bool = False
    MAX_HOLDING_MINUTES: int = 60 * 24 * 30

    MIN_SIGNAL_CONFIDENCE: float = 0.0
    BASE_SLIPPAGE_FACTOR: float = 0.001

    # --- Declarative declarations (config is the source of truth) ---
    instruments: list = field(default_factory=_default_instruments)
    venue: str = "backtest"

    # --- Author windows / sizing ---
    fast_window: int = 10
    slow_window: int = 30
    buying_power_fraction: float = 0.95


class ExampleEquityStrategy(StrategyBase):
    """Moving-average crossover on the equity close (reference strategy)."""

    name: ClassVar[str] = "example_equity"
    venue: ClassVar[str] = "backtest"

    def __init__(
        self,
        config: ExampleEquityConfig | None = None,
        *,
        data: object = None,
    ) -> None:
        # Config goes through the base constructor (which owns the
        # ``self.config`` instance attribute) so the subclass never shadows the
        # inherited class-attr declaration with a duplicate assignment — the
        # base also validates the venue id + config type at construction.
        # ``data`` is the source the host injected (live handler or replay
        # handler); the strategy owns it and reads it from ``fetch``.
        super().__init__(config or ExampleEquityConfig(), data=data)

    # ── data entry ─────────────────────────────────────────────────────────
    async def fetch(self, venue, *, stop=None, run_start=None):
        """One decision per settled 1h bar, awaited from the injected handler.

        ``self.data`` is the handler the host injected — a broker-backed live
        handler, or a replay handler over the run window in backtest. Its
        ``feed`` owns the schedule, the cadence, the ``BARS_LOOKBACK_DAYS``
        history seeding and the closed-bar slicing: it awaits each settled bar
        and hands over ``(frame, stamp)``, the frame ending at the last bar
        closed as of that bar's open stamp. This body only types the item into
        a ``Delivered``. It holds no state and reads no clock, so the same
        served series always yields the same frames.

        ``now`` is the settled bar's open stamp — the instant the venue session
        gate and the fill clock key on. The frame may end before it (the
        handler trims to closed bars), and may even be empty when an event
        precedes all the history the handler holds. ``venue`` is taken for
        session gating and fill routing only; it never serves data.
        ``run_start`` bounds the replayed events in a backtest; live passes
        ``None`` and reacts to every bar the source settles. Ending a pass while
        it awaits the next frame is the run's job, which cancels this generator
        and lets the handler drop its subscription in its own ``finally``.
        """
        source = self.data
        if source is None:
            raise RuntimeError(
                f"strategy {self.name!r} reads 1h bars but was given no data "
                "source; the host that runs it must inject one "
                "(the trader attaches a broker-backed handler, the backtester "
                "a replay handler) before the run"
            )
        instrument = self.config.instruments[0]
        lookback = pd.Timedelta(days=self.config.BARS_LOOKBACK_DAYS)
        async for frame, stamp in source.feed(
            instrument, "bars", _CADENCE, lookback=lookback, since=run_start
        ):
            yield Delivered(frame, stamp, _CADENCE)

    # ── author body ────────────────────────────────────────────────────────
    def decide(self, data, portfolio) -> list[Order]:
        """Single decision body: exits for open positions, then entries.

        ``data`` is one delivered window — the closed adjusted Close series for
        the ``1h`` subscription (an empty frame when the tick closed no bars);
        ``portfolio`` is the injected read-only portfolio holding this
        strategy's open positions. Returns a list of typed ``Order`` objects
        only — an exit/reduce is an opposite-side ``Order`` sized by the author
        from the open position, with the reason on ``tag``.
        """
        bars = data
        if bars.empty:
            return []
        close = bars["Close"]
        fast = close.rolling(self.config.fast_window).mean()
        slow = close.rolling(self.config.slow_window).mean()
        last_close = float(close.iloc[-1])
        at = bars.index[-1]

        instrument = self.config.instruments[0]
        out: list = []

        # Manage pass — evaluate the portfolio's open positions for exits.
        for pos in portfolio.open_positions(self.name):
            if not (
                exit_risk_hit(pos, self.config, spot=last_close, at=at)
                or _crossed(fast, slow, down=True)
            ):
                continue
            # An exit is the opposite-side order at the open quantity, reason
            # on ``tag`` — no separate exit type.
            side = Side.SELL if pos.direction > 0 else Side.BUY
            out.append(
                make_order(instrument, side, pos.qty, strategy=self.name, tag="exit")
            )

        # Signal pass — generate entries from the due bars, sized on the lot.
        if (
            _crossed(fast, slow, down=False)
            and len(portfolio.open_positions(self.name))
            < self.config.MAX_CONCURRENT_POSITIONS
        ):
            qty = size_equity_lot(
                portfolio,
                last_close,
                instrument=instrument,
                buying_power_fraction=self.config.buying_power_fraction,
            )
            if qty > 0:
                out.append(make_order(instrument, Side.BUY, qty, strategy=self.name))
        return out


def _crossed(fast_ma: pd.Series, slow_ma: pd.Series, *, down: bool) -> bool:
    """True when the fast/slow MA crossover occurred on the latest bar.

    ``down=False`` is a bullish cross (fast rising above slow); ``down=True``
    is a bearish cross (fast falling below slow). Requires two adjacent valid
    rows (the rolling MAs are NaN until ``slow_window`` bars accumulate).
    """
    if len(fast_ma) < 2:
        return False
    prev_fast, curr_fast = float(fast_ma.iloc[-2]), float(fast_ma.iloc[-1])
    prev_slow, curr_slow = float(slow_ma.iloc[-2]), float(slow_ma.iloc[-1])
    if any(pd.isna(v) for v in (prev_fast, curr_fast, prev_slow, curr_slow)):
        return False
    if down:
        return prev_fast >= prev_slow and curr_fast < curr_slow
    return prev_fast <= prev_slow and curr_fast > curr_slow


# Backwards-friendly alias (consumers may import by the pattern name).
StrategyConfig = ExampleEquityConfig
