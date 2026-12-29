"""example_equity — the public reference strategy (strategy-driven).

A deliberately simple moving-average crossover on the equity close. It exists
to (a) make the runnable pipeline work out-of-the-box without any private
alpha, and (b) act as the canonical example for ``docs/extensibility.md`` (the
add-a-strategy recipe). It is **not** tuned for profitability — it is a
harness, not an edge.

It is written against the strategy-driven surface: ``fetch`` is the strategy's
own data entry (it reads ``1h`` bars from the bar handler it holds as
``self.bars``, yielding one ``Delivered`` frame per closed bar) and
``decide(data, portfolio)`` is the single author body, which BOTH evaluates the
portfolio's open positions for exits and generates entries. The MA windows stay
the legacy 10/30 and the entry sizing keeps the ~0.95 buying-power fraction so
the entry decision sequence is stable over the shipped synthetic fixture — sized
on the instrument (lot/price precision) against the injected, read-only
portfolio.

The strategy owns its handler: a host that builds the strategy may pass one as
``bars=``, and a host that attaches it afterwards calls ``bind_data(source)`` —
the strategy's own convention for "here is the series I read", which the base
class knows nothing about. A host that provides neither is a wiring bug the
strategy reports itself when ``fetch`` finds no handler bound.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, ClassVar

import pandas as pd

from quant.core import Delivered, StrategyBase
from quant.instruments import EquityInstrument
from quant.order import Order, make_order
from quant.portfolio import Side
from quant.strategies.risk import exit_risk_hit
from quant.strategies.sizing import size_equity_lot
from quant.utils.strategy_config import BaseStrategyConfig
from quant.utils.time import closed_bar_asof

_SYMBOL = "SPY"
_CADENCE = "1h"

# Discovery window for the deterministic decision grid: the venue trims every
# read to the bars it actually holds (backtest: the seeded run window; live: the
# stream tail), so a fixed wide probe returns exactly the bars a strategy walks
# — the same bar-open stamps in both environments, anchored nowhere near today.
_PROBE_START = pd.Timestamp("2000-01-01")
_PROBE_END = pd.Timestamp("2030-12-31")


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
    """Moving-average crossover on the equity close (reference strategy).

    Reads one series — closed ``1h`` ``SPY`` bars — from the handler it holds as
    ``self.bars``. A strategy reading several series holds several such
    attributes, each bound from its own handler; nothing about that is on
    ``StrategyBase``.
    """

    name: ClassVar[str] = "example_equity"
    venue: ClassVar[str] = "backtest"

    def __init__(
        self,
        config: ExampleEquityConfig | None = None,
        *,
        bars: Any = None,
    ) -> None:
        # Config goes through the base constructor (which owns the
        # ``self.config`` instance attribute) so the subclass never shadows the
        # inherited class-attr declaration with a duplicate assignment — the
        # base also validates the venue id + config type at construction. The
        # base takes no data handler: ``bars`` is this strategy's own slot, for
        # a host that builds the strategy with its handler already in hand.
        super().__init__(config or ExampleEquityConfig())
        self.bars = bars
        # Live watermark: the newest bar already delivered. A live worker
        # re-invokes ``run`` in a loop, so this keeps each pass from replaying
        # the served history or deciding the same bar twice.
        self._last_delivered: pd.Timestamp | None = None

    def bind_data(self, source: Any) -> None:
        """Attach the bar handler the host resolved for this strategy.

        The host calls this before the run when the strategy defines it; a host
        that already passed ``bars=`` to the constructor needs no second
        binding. Only this strategy decides which attribute its handler lands
        on.
        """
        self.bars = source

    # ── data entry ─────────────────────────────────────────────────────────
    async def fetch(self, venue, *, stop=None, run_start=None):
        """One decision per closed 1h bar, read from the bound bar handler.

        Reads the served ``(SPY, bars, 1h)`` bar-open stamps from ``self.bars``
        (the probe window — the source trims it to the bars it holds), then for
        each stamp pulls the ``BARS_LOOKBACK_DAYS`` trailing window as of that
        tick and yields one ``Delivered`` frame. ``now`` is the bar-open stamp:
        the session gate, the fill clock, and every decision record key on that
        same deterministic instant. ``venue`` is taken for the session gate and
        fill routing only — it never serves data.

        Two modes, one generator:

        * **Backtest** (``run_start`` given) replays every served stamp from the
          run start — pre-run bars serve lookback only.
        * **Live** (``run_start`` is ``None``) reacts to bars as they close: it
          starts at the newest closed bar on a fresh boot and at the last
          delivered watermark afterwards, skipping the served history so a
          worker that re-invokes ``run`` never replays it or decides the same
          bar twice. The ``stop`` event ends the pass promptly.
        """
        source = self.bars
        if source is None:
            raise RuntimeError(
                f"strategy {self.name!r} reads 1h bars but no bar handler is "
                "bound; the host that runs it must pass one to the constructor "
                "or call bind_data() "
                "(the trader attaches a broker-backed handler, the backtester "
                "a replay handler) before the run"
            )
        instrument = self.config.instruments[0]
        grid = source.get_data(instrument, "bars", _CADENCE, _PROBE_START, _PROBE_END)
        if grid is None or grid.empty:
            return
        stamps = grid.sort_index().index
        lookback = pd.Timedelta(days=self.config.BARS_LOOKBACK_DAYS)
        if run_start is not None:
            at_least: pd.Timestamp | None = pd.Timestamp(run_start)
        else:
            at_least = self._last_delivered
            if at_least is None:
                # Fresh live boot: act on the newest closed bar, never on the
                # history the data source happens to hold.
                at_least = stamps.max()
        for ts in stamps:
            if stop is not None and stop.is_set():
                return
            if at_least is not None and ts < at_least:
                continue
            if (
                run_start is None
                and self._last_delivered is not None
                and ts <= self._last_delivered
            ):
                continue
            # Serve the window the tick's last closed bar ends at, so the
            # handler's closed-bar trim lands on the identical shape the
            # deterministic backtest served per bar.
            closed = closed_bar_asof(ts, _CADENCE)
            window = source.get_data(
                instrument, "bars", _CADENCE, closed - lookback, closed
            )
            if run_start is None:
                self._last_delivered = ts
            yield Delivered(window, ts, _CADENCE)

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
