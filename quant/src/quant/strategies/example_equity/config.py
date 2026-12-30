"""Configuration owned by the reference equity strategy (``example_equity``).

A strategy owns its config. This dataclass belongs to ``example_equity`` —
nothing in the engine or the backtest driver reads it, and ``StrategyBase``
stores whatever config object a strategy hands it without interpreting a
single field. The values group into:

* the author body's policy — how many positions may be open at once, the
  stop-loss / take-profit / max-holding exits, the moving-average windows, and
  the share of buying power one entry may use;
* the declarations the strategy routes on — the typed ``instruments`` it trades
  and the registered ``venue`` its orders go to;
* the run knobs a host copies onto its backtest driver so simulated fills land
  where live ones would — ``PRE_LOAD_DAYS`` (indicator warm-up before the run
  starts), ``INITIAL_CAPITAL`` (starting equity), ``DATA_DELAY`` (feed delay in
  minutes) and ``BASE_SLIPPAGE_FACTOR``;
* ``BARS_LOOKBACK_DAYS``, the trailing window ``fetch`` reads per decision.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from quant.instruments import EquityInstrument

_SYMBOL = "SPY"


def _equity_instrument() -> EquityInstrument:
    """The single traded equity instrument (venue ``backtest`` by default)."""
    return EquityInstrument(
        symbol=_SYMBOL,
        venue="backtest",
        price_precision=2,
        lot_size=1,
    )


def _default_instruments() -> list[EquityInstrument]:
    """The one-instrument universe this strategy trades by default."""
    return [_equity_instrument()]


@dataclass
class ExampleEquityConfig:
    """Everything the reference strategy, and a host running it, needs to know.

    The MA windows and the buying-power fraction are this strategy's own entry
    rule; the risk fields drive its exit evaluation; ``instruments`` / ``venue``
    are the declarations its orders route on. ``venue`` is registry-checked by
    ``StrategyBase`` at construction rather than here, so this module stays a
    plain data module with no venue import.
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

    # Feed delay in minutes: the source-of-truth gap between a bar's close and
    # the quote it carries, so a simulated fill lands `T+I+delay` — the same
    # instant a live fill would.
    DATA_DELAY: int = 0

    # Trailing calendar window each decision reads; must cover the longest
    # indicator the author body computes (the moving-average warm-up here).
    BARS_LOOKBACK_DAYS: int = 120

    # --- Declarative declarations (the config is their source of truth) ---
    instruments: list = field(default_factory=_default_instruments)
    venue: str = "backtest"

    # --- Author windows / sizing ---
    fast_window: int = 10
    slow_window: int = 30
    buying_power_fraction: float = 0.95

    def __post_init__(self) -> None:
        """Fail fast on a value that would otherwise break the run quietly.

        Each check names a value the strategy or its host really uses: a
        negative pre-load window would invert the warm-up, a non-positive
        capital or position cap would leave the strategy unable to trade, and a
        non-list ``instruments`` / non-string ``venue`` would fail much deeper.
        Disable sentinels stay legal by design (``TAKE_PROFIT_PERCENT=-1``, a
        large ``STOP_LOSS_PERCENT``), so no check constrains them.
        """
        errors: list[str] = []

        def _require(condition: bool, message: str) -> None:
            if not condition:
                errors.append(message)

        _require(self.PRE_LOAD_DAYS >= 0, "PRE_LOAD_DAYS must be >= 0")
        _require(self.INITIAL_CAPITAL > 0, "INITIAL_CAPITAL must be > 0")
        _require(
            self.MAX_CONCURRENT_POSITIONS >= 1,
            "MAX_CONCURRENT_POSITIONS must be >= 1",
        )
        _require(self.MAX_HOLDING_MINUTES > 0, "MAX_HOLDING_MINUTES must be > 0")
        _require(self.BASE_SLIPPAGE_FACTOR >= 0, "BASE_SLIPPAGE_FACTOR must be >= 0")
        _require(self.DATA_DELAY >= 0, "DATA_DELAY must be >= 0")
        _require(self.BARS_LOOKBACK_DAYS >= 1, "BARS_LOOKBACK_DAYS must be >= 1")
        _require(
            isinstance(self.instruments, list),
            "instruments must be a list of Instrument declarations",
        )
        _require(
            isinstance(self.venue, str),
            "venue must be a str identifying a registered venue (e.g. 'backtest')",
        )

        if errors:
            joined = "\n  - ".join(errors)
            raise ValueError(f"Invalid {type(self).__name__}:\n  - {joined}")
