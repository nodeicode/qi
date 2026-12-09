"""Strategy-owned sizing + risk exits.

Verifies the folded-in replacement for the deleted ``quant.core.sizing``
registry: the author-side helper ``size_equity_lot`` sizes entries from
instrument contract facts + the read-only portfolio, the ``exit_risk_hit``
predicate reproduces the legacy stop/take/max-hold conditions, and a
declarative author body folds both into ``decide`` and evaluates its
portfolio positions for exits. A zero sizing result means no order.
"""

from __future__ import annotations

import datetime

import pytest

from quant.instruments import EquityInstrument
from quant.portfolio import Portfolio
from quant.strategies.risk import exit_risk_hit
from quant.strategies.sizing import size_equity_lot


class _Config:
    """Declarative config shape: per-risk fields an author reads (lowercase)."""

    def __init__(self, **kw) -> None:
        self.__dict__.update(kw)


# ========================================================================
# size_equity_lot — equity contract facts + portfolio buying power
# ========================================================================


class TestSizeEquityLot:
    def test_sizes_from_buying_power_fraction(self) -> None:
        inst = EquityInstrument(symbol="SPY", venue="backtest")
        pf = Portfolio(starting_equity=100_000.0)
        # Buying power = equity (100k) * fraction (0.95) = 95k -> 95_000 / 100.
        qty = size_equity_lot(pf, 100.0, instrument=inst, buying_power_fraction=0.95)
        assert qty == 950

    def test_respects_lot_size(self) -> None:
        inst = EquityInstrument(symbol="SPY", venue="backtest", lot_size=100)
        pf = Portfolio(starting_equity=10_000.0)
        # 10_000 / 133 → 75 shares, floored to 100-share lots → 0 (no order).
        assert size_equity_lot(pf, 133.0, instrument=inst) == 0
        # 10_000 / 100 → 100 shares → exactly one lot.
        assert size_equity_lot(pf, 100.0, instrument=inst) == 100

    def test_zero_entry_price_means_no_trade(self) -> None:
        inst = EquityInstrument(symbol="SPY", venue="backtest")
        pf = Portfolio(starting_equity=10_000.0)
        assert size_equity_lot(pf, 0.0, instrument=inst) == 0

    def test_unaffordable_price_sizes_to_zero(self) -> None:
        inst = EquityInstrument(symbol="SPY", venue="backtest")
        pf = Portfolio(starting_equity=10_000.0)
        assert size_equity_lot(pf, 1_000_000.0, instrument=inst) == 0


# ========================================================================
# exit_risk_hit — the legacy stop/take/max-hold conditions, folded
# ========================================================================


class TestExitRiskHit:
    def test_stop_loss_long(self) -> None:
        cfg = _Config(stop_loss_percent=0.05, take_profit_percent=-1.0)
        pos = _Config(entry_price=100.0, direction=1)
        assert exit_risk_hit(pos, cfg, spot=94.0) is True  # -6% <= -5%
        assert exit_risk_hit(pos, cfg, spot=96.0) is False  # -4% > -5%

    def test_stop_loss_short(self) -> None:
        cfg = _Config(stop_loss_percent=0.05, take_profit_percent=-1.0)
        pos = _Config(entry_price=100.0, direction=-1)
        assert exit_risk_hit(pos, cfg, spot=106.0) is True
        assert exit_risk_hit(pos, cfg, spot=104.0) is False

    def test_take_profit_long(self) -> None:
        cfg = _Config(stop_loss_percent=0.10, take_profit_percent=2.0)
        pos = _Config(entry_price=100.0, direction=1)
        assert exit_risk_hit(pos, cfg, spot=310.0) is True  # +210% ≥ +200%
        assert exit_risk_hit(pos, cfg, spot=290.0) is False

    def test_take_profit_legacy_minus_one_disables(self) -> None:
        # The legacy disabled sentinel: TAKE_PROFIT_PERCENT <= 0 never fires.
        cfg = _Config(stop_loss_percent=0.05, take_profit_percent=-1.0)
        pos = _Config(entry_price=100.0, direction=1)
        assert exit_risk_hit(pos, cfg, spot=1000.0) is False

    def test_stop_loss_legacy_uppercase_spelling(self) -> None:
        # Legacy uppercase config spellings are read as-is.
        cfg = _Config(STOP_LOSS_PERCENT=0.30, TAKE_PROFIT_PERCENT=-1.0)
        pos = _Config(entry_price=100.0, direction=1)
        assert exit_risk_hit(pos, cfg, spot=69.0) is True
        assert exit_risk_hit(pos, cfg, spot=71.0) is False

    def test_max_hold_from_legacy_config(self) -> None:
        cfg = _Config(MAX_HOLDING_MINUTES=60)
        entry = datetime.datetime(2024, 1, 2, 10, 0)
        pos = _Config(entry_time=entry, direction=1)
        at = datetime.datetime(2024, 1, 2, 11, 1)  # 61 minutes later
        assert exit_risk_hit(pos, cfg, at=at) is True
        at_ok = datetime.datetime(2024, 1, 2, 10, 59)  # 59 minutes later
        assert exit_risk_hit(pos, cfg, at=at_ok) is False

    def test_accepts_legacy_position_dict(self) -> None:
        cfg = _Config(STOP_LOSS_PERCENT=0.05, TAKE_PROFIT_PERCENT=-1.0)
        pos = {"EntryPrice": 100.0, "Direction": 1}
        assert exit_risk_hit(pos, cfg, spot=94.0) is True

    def test_no_spot_skips_stop_take_but_still_checks_max_hold(self) -> None:
        cfg = _Config(stop_loss_percent=0.05, take_profit_percent=-1.0)
        pos = _Config(entry_price=100.0, direction=1)
        assert exit_risk_hit(pos, cfg) is False  # no legs to evaluate
        held = _Config(
            entry_price=100.0,
            direction=1,
            entry_time=datetime.datetime(2024, 1, 1, 0, 0),
        )
        assert (
            exit_risk_hit(
                held,
                _Config(max_holding_minutes=10),
                at=datetime.datetime(2024, 1, 1, 0, 11),
            )
            is True
        )


# ========================================================================
# Incompatible portfolios — sizing fails loudly, never on cash
# ========================================================================


class TestIncompatiblePortfolioRaises:
    """Sizing against a portfolio without a callable ``equity(prices)`` raises.

    The old code silently fell back to ``cash`` — sizing off the wrong base
    when the account held open positions. An incompatible portfolio is a
    wiring bug and must be loud.
    """

    @staticmethod
    def _bare_portfolio(**attrs) -> object:
        return type("BarePortfolio", (), attrs)()

    def test_equity_lot_raises_on_cash_only_portfolio(self) -> None:
        inst = EquityInstrument(symbol="SPY", venue="backtest")
        incompatible = self._bare_portfolio(cash=1_000_000.0)

        with pytest.raises(TypeError, match="callable equity"):
            size_equity_lot(incompatible, 100.0, instrument=inst)

    def test_callable_equity_path_unchanged(self) -> None:
        """The Portfolio primitive and its engine-injected read-only view both
        expose a callable ``equity(prices)`` and size exactly as before."""
        inst = EquityInstrument(symbol="SPY", venue="backtest")
        pf = Portfolio(starting_equity=100_000.0)

        assert (
            size_equity_lot(pf, 100.0, instrument=inst, buying_power_fraction=0.95)
            == 950
        )
        assert (
            size_equity_lot(
                pf.read_only(), 100.0, instrument=inst, buying_power_fraction=0.95
            )
            == 950
        )
