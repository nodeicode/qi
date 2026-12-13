"""example_equity — the public reference strategy (strategy-owned run).

A deliberately simple moving-average crossover on the equity close. It exists
to (a) make the strategy primitive runnable out-of-the-box without any private
alpha, and (b) act as the canonical example for ``docs/extensibility.md``
(add-a-strategy recipe). It is **not** tuned for profitability — it is a
harness, not an edge.

It is written against the ``StrategyBase`` surface: declare the typed
instrument, a ``bars`` feed (one ``(venue, symbol, datatype, cadence)``
identity), and a venue, then implement ``fetch(now, venue)`` (publish the
closed windows at the strategy's own cadence) and the single author body
``decide(data, portfolio)`` which BOTH evaluates the portfolio's open
positions for exits and generates entries — both roles folded into the one
author body. The MA windows stay the legacy 10/30 and the entry sizing keeps
the ~0.95 buying-power fraction so the entry decision sequence reproduces the
pre-change reference over the same synthetic fixture — now sized on the
instrument (lot/price precision) against the injected, read-only portfolio,
never via ``CAPITAL_PER_TRADE``/``SIZING_STRATEGIES``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import cast

import pandas as pd

from quant.core import StrategyBase
from quant.data import Feed
from quant.instruments import EquityInstrument
from quant.order import Order, make_order
from quant.portfolio import Side
from quant.portfolio.portfolio import _ReadOnlyPortfolio
from quant.strategies.risk import exit_risk_hit
from quant.strategies.sizing import size_equity_lot
from quant.utils.strategy_config import BaseStrategyConfig
from quant.venue.base import Venue

_SYMBOL = "SPY"


def _equity_instrument() -> EquityInstrument:
    """The single traded equity instrument (venue ``backtest`` by default)."""
    return EquityInstrument(
        symbol=_SYMBOL,
        venue="backtest",
        price_precision=2,
        lot_size=1,
    )


def _bars_feed() -> Feed:
    """The strategy's single ``(SPY, "bars", "1h")`` bars feed."""
    inst = _equity_instrument()
    return Feed(symbol=inst.symbol, venue=inst.venue, cadence="1h")


def _default_instruments():
    return [_equity_instrument()]


def _default_feeds():
    return [_bars_feed()]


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
    feeds: list = field(default_factory=_default_feeds)
    venue: str = "backtest"

    # --- Author windows / sizing ---
    fast_window: int = 10
    slow_window: int = 30
    buying_power_fraction: float = 0.95


class ExampleEquityStrategy(StrategyBase):
    """Moving-average crossover on the equity close (reference strategy)."""

    name: str = "example_equity"
    venue: str = "backtest"
    #: The config narrows in the author body, exposing the author windows.
    config: ExampleEquityConfig

    def __init__(self, config: ExampleEquityConfig | None = None) -> None:
        self.config = config or ExampleEquityConfig()
        super().__init__()  # validates config type, methods, and venue id

    # ── data entry: publish closed windows at the strategy's own cadence ──
    def fetch(self, now: object, venue: Venue) -> None:
        """Publish the just-closed window of each declared feed (bar-aligned).

        For every declared feed whose ``closed_bar_asof(now, cadence)``
        advanced past the strategy's last delivered boundary, the settled
        lookback window (the same span ``decide`` needs for its rolling MAs)
        is read from the venue's data source and published into the delivery
        queue. The cursor records the boundary only after a successful
        publish, so a read that fails or has no source is re-offered on the
        next fetch instead of being skipped forever. A cadence that closed
        nothing is not due — no publish, no-op.
        """
        data_source = getattr(venue, "data_source", None)
        for feed in self.feeds:
            boundary = self.next_closed(feed, now)
            if boundary is None:
                continue
            start = boundary - pd.Timedelta(
                days=int(getattr(self.config, "BARS_LOOKBACK_DAYS", 120))
            )
            get_data = getattr(data_source, "get_data", None)
            if get_data is None:
                self._log.warning(
                    "no data source on venue %s; cannot serve feed %s",
                    getattr(venue, "id", venue),
                    feed,
                )
                continue
            window = get_data(feed, start, boundary)
            self.publish(feed, window, now=now)
            self.advance_closed(feed, boundary)

    # ── author body ────────────────────────────────────────────────────────
    def decide(self, data: object, portfolio: object) -> list[Order]:
        """Single decision body: exits for open positions, then entries.

        ``data`` is the published closed adjusted bars window for the 1h feed
        (empty when nothing was delivered — never ``None``); ``portfolio`` is
        the injected read-only portfolio holding this strategy's open
        positions. Returns a list of typed ``Order`` objects only — an
        exit/reduce is an opposite-side ``Order`` sized by the author from
        the open position, with the reason on ``tag``.
        """
        account = cast("_ReadOnlyPortfolio", portfolio)
        bars = data if isinstance(data, pd.DataFrame) else pd.DataFrame()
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
        for pos in account.open_positions(self.name):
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
            and len(account.open_positions(self.name))
            < self.config.MAX_CONCURRENT_POSITIONS
        ):
            qty = size_equity_lot(
                account,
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
