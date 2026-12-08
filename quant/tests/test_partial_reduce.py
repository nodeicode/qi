"""Partial reduce via the portfolio order book (spec `decision-engine`).

The decision surface is orders only: an exit or reduce is an ordinary
opposite-side ``Order`` the author sizes, and the injected portfolio
reconciles each returned fill through ``Portfolio.apply_fill`` ->
``Position.apply`` (same-direction adjust, opposing partial reduce, opposing
full close, overshoot flip). These tests pin that reconciliation contract with
the real backtest fill machinery (``BacktestExecutionClient``), so a partial
reduce is first-class — the full-close-only path is gone and never consulted.
"""

from __future__ import annotations

import pytest

from quant.instruments import EquityInstrument
from quant.order import make_order
from quant.portfolio import Portfolio, Side
from quant.venue import BacktestExecutionClient

_SPY = EquityInstrument(symbol="SPY", venue="backtest", price_precision=2, lot_size=1)


def _client(pf: Portfolio) -> BacktestExecutionClient:
    """Backtest client pricing buys at 100 and sells at 120 (same as #1)."""
    return BacktestExecutionClient(
        price_source=lambda order: 100.0 if order.side is Side.BUY else 120.0,
        portfolio=pf,
    )


def _open(pf: Portfolio, qty: float = 10.0) -> BacktestExecutionClient:
    """Open a long *qty* at 100 through the real fill path."""
    client = _client(pf)
    fill = client.submit(make_order(_SPY, Side.BUY, qty, strategy="reduce"))
    assert fill is not None
    assert pf.position("backtest", "SPY").direction == 1
    return client


def test_trim_reduces_open_quantity_with_partial_realized_pnl() -> None:
    """An opposing order for a fraction of the open qty reduces to 6 open."""
    pf = Portfolio(starting_equity=100_000.0)
    client = _open(pf, 10)

    assert client.submit(make_order(_SPY, Side.SELL, 4, strategy="reduce")) is not None

    pos = pf.position("backtest", "SPY")
    assert pos is not None
    assert pos.qty == 6  # 10 - 4 stays open
    assert pos.direction == 1  # still long
    assert pos.avg_price == pytest.approx(100.0)  # weighted avg unchanged
    # Partial realized PnL on the closed 4 @ (120 - 100).
    assert pos.realized_pnl == pytest.approx(80.0)
    assert pf.realized_pnl() == pytest.approx(80.0)


def test_full_close_is_an_order_too() -> None:
    """An opposing order at the full open qty closes the position and books PnL."""
    pf = Portfolio(starting_equity=100_000.0)
    client = _open(pf, 10)

    assert client.submit(make_order(_SPY, Side.SELL, 10, strategy="reduce")) is not None

    assert pf.position("backtest", "SPY") is None  # popped to the closed ledger
    assert pf.realized_pnl() == pytest.approx(200.0)  # 10 * (120 - 100)
    # The realized close is recorded in the trade log (running-equity source).
    assert sum(t["PnL"] for t in client.trade_log) == pytest.approx(200.0)


def test_overshoot_reconciles_as_a_flip() -> None:
    """An opposing order beyond the open qty closes it and reopens flipped."""
    pf = Portfolio(starting_equity=100_000.0)
    client = _open(pf, 10)

    assert client.submit(make_order(_SPY, Side.SELL, 15, strategy="reduce")) is not None

    pos = pf.position("backtest", "SPY")
    assert pos is not None
    assert pos.direction == -1  # residual 5 reopens short
    assert pos.qty == 5
    assert pos.avg_price == pytest.approx(120.0)
    # The closed 10 realize +20 each; the flipped residual carries no PnL yet.
    assert pos.realized_pnl == pytest.approx(0.0)
    assert pf.realized_pnl() == pytest.approx(200.0)
    assert sum(t["PnL"] for t in client.trade_log) == pytest.approx(200.0)
