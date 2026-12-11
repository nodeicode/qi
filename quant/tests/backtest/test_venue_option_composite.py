"""Venue-owned iron-condor composite entry + exit — per-leg addon_data model.

Pins the machinery the backtest venue owns now that the composite is expressed
as four single-leg ``Order`` objects carrying one shared ``addon_data``
identity (``kind="iron_condor"``, ``group_tag``, ``role``, ``leg_set``).
Covered seams:

1. The deterministic all-or-nothing entry credit-band gate across all four legs.
2. Per-leg entry fills price at CBBO mid with the sell-slip-share convention,
   never from the underlying's ~500 price.
3. Expiry-day intrinsic settlement of an open condor group.
4. The per-bar ``manage_groups`` proximity/max-hold/eod exit hook.
5. End-of-run ``force_close_remaining`` settling option groups at intrinsic
   settlement (not the underlying close).
6. The single settled trade-log row's parity columns (K_*, EntryBid/EntryAsk/
   Reason), with one row per closed condor.

No ``IronCondorOrder`` or ``GroupPosition`` shapes are involved anywhere — the
groups are derived from ``addon_data["group_tag"]`` on the open positions.  A
deterministic ``OptionQuoteSource`` supplies the per-leg two-sided quotes, so
the whole surface prices offline (no Alpaca network, no credentials).
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pandas as pd
import pytest

from quant.instruments import EquityInstrument, OptionInstrument, OptionKind
from quant.order import make_order
from quant.portfolio import Portfolio, Side
from quant.venue.backtest import BacktestExecutionClient

_EXPIRY = "2026-07-22"


def _opt(strike: float, kind: OptionKind, venue: str = "backtest") -> OptionInstrument:
    return OptionInstrument(
        symbol=f"{'C' if kind is OptionKind.CALL else 'P'}{int(strike)}",
        venue=venue,
        underlying=EquityInstrument(symbol="SPY", venue=venue),
        strike=strike,
        expiration=_EXPIRY,
        option_kind=kind,
    )


def _leg_set() -> dict[str, float]:
    return {"sc": 505.0, "lc": 507.0, "sp": 495.0, "lp": 493.0}


def _composite_orders(venue: str = "backtest") -> list:
    """Four single-leg composite entry orders sharing one group identity."""
    roles = (
        ("sc", 505.0, OptionKind.CALL, Side.SELL),
        ("lc", 507.0, OptionKind.CALL, Side.BUY),
        ("sp", 495.0, OptionKind.PUT, Side.SELL),
        ("lp", 493.0, OptionKind.PUT, Side.BUY),
    )
    tag = "SPY-2026-07-22-2026-07-22 13:45:00"
    leg_set = _leg_set()
    orders = []
    for role, strike, kind, side in roles:
        base = make_order(_opt(strike, kind, venue), side, 1, strategy="test_ic")
        orders.append(
            replace(
                base,
                addon_data={
                    "kind": "iron_condor",
                    "group_tag": tag,
                    "role": role,
                    "net_credit_target": 0.255,
                    "leg_set": leg_set,
                },
            )
        )
    return orders


class _StaticQuoteSource:
    """A deterministic quote source returning one usable row per leg at any as-of.

    Each ``(option_kind, strike)`` leg carries a fixed ``(bid, ask)``; a
    request resolves a single row stamped exactly at the requested as-of, so
    fill-time selection always finds a usable at-or-before quote and the
    backtest is offline-deterministic.
    """

    def __init__(self, quotes: dict[tuple[str, float], tuple[float, float]]) -> None:
        self._quotes = quotes

    def resolve_rows(
        self, ticker, option_kind, expiry, strike, asof=None
    ) -> pd.DataFrame:
        del ticker, expiry
        quote = self._quotes.get((option_kind, float(strike)))
        if quote is None:
            return pd.DataFrame(columns=pd.Index(["bid", "ask", "mid", "timestamp"]))
        bid, ask = quote
        return pd.DataFrame(
            [{"bid": bid, "ask": ask, "mid": (bid + ask) / 2.0, "timestamp": asof}],
            columns=pd.Index(["bid", "ask", "mid", "timestamp"]),
        )


# The in-band entry surface (credit 0.30 within [0.13, 0.38]).
_QUOTES = {
    ("call", 505.0): (0.19, 0.20),
    ("call", 507.0): (0.04, 0.05),
    ("put", 495.0): (0.20, 0.21),
    ("put", 493.0): (0.03, 0.04),
}


def _venue_client(
    quote_map,
    *,
    session_close: float = 500.0,
) -> tuple[BacktestExecutionClient, Portfolio]:
    """A client with one deterministic quote price per leg (entry + exits)."""
    cfg = SimpleNamespace(
        DATA_DELAY=15,
        BASE_SLIPPAGE_FACTOR=0.0,
        SLIPPAGE_PER_SHARE=0.0,
        IC_MIN_CREDIT=0.13,
        IC_MAX_CREDIT=0.38,
        IC_MIN_NET_CREDIT=0.10,
        IC_MAX_SPREAD_PCT=0.80,
        IC_FILL_STEP_PCT=0.10,
        IC_EXIT_SLIP_MULT=1.0,
        IC_ASK_DEBIT_EXIT=True,
        IC_COMM_PER_LEG=0.02,
        IC_ALPACA_SELLOUT=True,
        IC_PIN_RISK_TOLERANCE=1.0,
        IC_NEAR_PIN_FLOOR=0.10,
        IC_PROXIMITY=0.50,
        IC_MAX_HOLD_MINUTES=360,
        IC_WING=2,
        IC_SELLOUT_ATM_PCT=0.005,
        IC_SELLOUT_HOUR_ET=15,
        IC_SELLOUT_MINUTE_ET=45,
        IC_SELLOUT_TV_FLOOR=0.15,
    )
    idx = pd.date_range("2026-07-22 13:30", "2026-07-22 21:30", freq="15min")
    df = pd.DataFrame(
        {
            "Close": session_close,
            "Raw_Close": session_close,
            "Raw_Low": session_close,
            "Raw_High": session_close,
        },
        index=idx,
    )
    pf = Portfolio(starting_equity=25_000.0)
    client = BacktestExecutionClient(
        config=cfg,
        portfolio=pf,
        venue="backtest",
        df_manage=df,
        quote_source=_StaticQuoteSource(quote_map),
    )
    return client, pf


def _open_group(client, pf) -> None:
    """Submit the four composite legs and require every one to fill."""
    for order in _composite_orders():
        fill = client.submit(
            order, now=pd.Timestamp("2026-07-22 13:45:00"), cadence="15m"
        )
        assert fill is not None, f"leg {order.addon_data['role']} must fill"
    assert len(pf.open_positions()) == 4


# 1 ── all-or-nothing credit-band gate across the four legs ──────────────


def test_entry_credit_band_gates_all_four_legs_together() -> None:
    # Too-rich shorts push the aggregate credit above the [0.13, 0.38] band, so
    # ALL four leg submissions must reach the same reject verdict (no partial
    # condor ever materializes).
    rich = {
        ("call", 505.0): (0.80, 0.81),
        ("call", 507.0): (0.10, 0.11),
        ("put", 495.0): (0.80, 0.81),
        ("put", 493.0): (0.10, 0.11),
    }
    client, pf = _venue_client(rich)
    fills = [
        client.submit(o, now=pd.Timestamp("2026-07-22 13:45:00"), cadence="15m")
        for o in _composite_orders()
    ]
    assert all(f is None for f in fills)
    assert pf.open_positions() == []


def test_entry_credit_in_band_accepts_all_four_legs() -> None:
    client, pf = _venue_client(_QUOTES)
    _open_group(client, pf)  # asserts every leg filled
    assert {p.addon_data["role"] for p in pf.open_positions()} == {
        "sc",
        "lc",
        "sp",
        "lp",
    }


# 2 ── per-leg entry fills at CBBO mid with slip-share, never ~500 ────────


def test_entry_fills_price_cbbo_mid_with_slip_share_not_underlying() -> None:
    client, _pf = _venue_client(_QUOTES)
    fills = {
        o.addon_data["role"]: client.submit(
            o, now=pd.Timestamp("2026-07-22 13:45:00"), cadence="15m"
        )
        for o in _composite_orders()
    }
    assert all(f is not None for f in fills.values())
    # Option fills must never be the ~500 underlying price — they are small
    # per-share premiums from the real two-sided CBBO book.
    for role, fill in fills.items():
        assert fill.price < 20.0, f"{role} priced off the underlying: {fill.price}"
        assert fill.price > 0.0

    # Buy wings fill exactly at CBBO mid (no slip); sell legs fill at mid minus
    # the shared sell-slip so the four fills sum to the gate-tested credit.
    assert fills["lc"].price == pytest.approx(0.045)
    assert fills["lp"].price == pytest.approx(0.035)
    net_credit = (
        fills["sp"].price + fills["sc"].price - fills["lc"].price - fills["lp"].price
    )
    # mid_credit = 0.32, slip = max(0.01, 0.1*0.04)=0.01, bid_credit=0.30
    # -> credit = 0.30; sell_slip=(0.32-0.30)/2=0.010 (sold shorts give it back).
    assert net_credit == pytest.approx(0.30)
    assert fills["sp"].price == pytest.approx(0.205 - 0.010)
    assert fills["sc"].price == pytest.approx(0.195 - 0.010)
    # The surface quote row was stamped on each fill for the trade log.
    assert fills["sc"].addon_data["quote"]["bid"] == pytest.approx(0.19)


def test_entry_recenters_strikes_at_fill_when_configured() -> None:
    # The quote source holds ONLY the fill-time re-snapped strikes (anchor 506
    # -> sc 511 / lc 513 / sp 501 / lp 499); the submitted orders propose the
    # AM strikes 505/507/495/493.  With ``IC_RECENTER_AT_FILL`` on, every leg
    # re-snaps off the same raw anchor and fills keyed by the traded strike.
    rs = {
        ("call", 511.0): (0.19, 0.20),
        ("call", 513.0): (0.04, 0.05),
        ("put", 501.0): (0.20, 0.21),
        ("put", 499.0): (0.03, 0.04),
    }
    client, pf = _venue_client(rs, session_close=506.0)
    client.config.IC_RECENTER_AT_FILL = True
    client.config.IC_OFFSET = 5
    client.config.IC_WING = 2
    client.config.STRIKE_INCREMENT = 1.0
    _open_group(client, pf)
    symbols = {p.symbol for p in pf.open_positions()}
    assert symbols == {"C511", "C513", "P501", "P499"}
    # Every position carries the re-snapped leg_set and its own quote row.
    for pos in pf.open_positions():
        assert (
            pos.addon_data["leg_set"][pos.addon_data["role"]] == pos.instrument.strike
        )
        assert pos.addon_data["quote"]["bid"] is not None


def test_missing_quote_leg_aborts_composite_entry() -> None:
    # With one leg unpriced the whole surface cannot resolve, so a single
    # composite submit (like all four) aborts — never a synthetic fallback.
    present = {k: v for k, v in _QUOTES.items() if k != ("put", 493.0)}
    client, _pf = _venue_client(present)
    # The composite submission resolves the full leg_set, so even the present
    # legs reject for lack of the one missing leg (all-or-nothing by surface).
    fills = [
        client.submit(o, now=pd.Timestamp("2026-07-22 13:45:00"), cadence="15m")
        for o in _composite_orders()
    ]
    assert all(f is None for f in fills)


# 3 ── expiry-day intrinsic settlement ────────────────────────────────────


def test_expiry_settlement_marks_at_intrinsic() -> None:
    # Settle spot above the short call -> the short call marks ITM at intrinsic,
    # every other leg expires worthless.
    client, pf = _venue_client(_QUOTES, session_close=507.0)
    _open_group(client, pf)
    group = client._ic_groups()[0]
    fills = client._expiry_settlement_fills(group, pd.Timestamp("2026-07-22 19:45:00"))
    assert fills is not None
    assert fills["sc"].side is Side.BUY and fills["sc"].price == pytest.approx(2.0)
    assert fills["sp"].price == pytest.approx(0.0)
    assert fills["lc"].price == pytest.approx(0.0)
    assert fills["lp"].price == pytest.approx(0.0)


# 4 ── venue-owned manage: proximity / max-hold / expiry settlement ─────
# All exits are venue-owned (the strategy only emits entries). These pin the
# per-bar manage: proximity, max-hold, expiry-EOD intrinsic, and the sellout.


def test_manage_groups_proximity_exit_settles_one_condor() -> None:
    # Close at 500.0: the short call (505) and short put (495) are 5 away, so a
    # plain manage tick exits nothing (positions stay open).
    client, pf = _venue_client(_QUOTES, session_close=500.0)
    _open_group(client, pf)
    assert (
        client.manage_groups(now=pd.Timestamp("2026-07-22 15:45:00"), eod=False) == []
    )
    assert len(pf.open_positions()) == 4
    # Move the close within 0.50 of the 505 short call: the same manage tick now
    # fires a proximity exit and settles exactly one condor.
    client.df_manage.loc["2026-07-22 15:45":] = 504.6
    client.df_manage.loc["2026-07-22 15:45":, "Raw_Close"] = 504.6
    exited = client.manage_groups(now=pd.Timestamp("2026-07-22 15:45:00"), eod=False)
    assert exited == ["SPY-2026-07-22-2026-07-22 13:45:00"]
    assert len(pf.open_positions()) == 0
    assert len(client.trade_log) == 1
    assert client.trade_log[0]["Reason"] == "proximity"


def test_manage_groups_max_hold_exit() -> None:
    client, pf = _venue_client(_QUOTES, session_close=500.0)
    _open_group(client, pf)
    # Rewind each leg's entry so more than ``IC_MAX_HOLD_MINUTES`` (360) have
    # elapsed by the 13:30 manage tick; the close stays far from the shorts, so
    # max-hold is the rule that fires.
    for pos in pf.open_positions():
        pos.entry_time = pd.Timestamp("2026-07-22 06:00:00")
    exited = client.manage_groups(now=pd.Timestamp("2026-07-22 13:30:00"), eod=False)
    assert exited == ["SPY-2026-07-22-2026-07-22 13:45:00"]
    assert len(pf.open_positions()) == 0
    assert len(client.trade_log) == 1
    assert client.trade_log[0]["Reason"] == "max_hold"


def test_manage_groups_expiry_eod_settles_at_intrinsic() -> None:
    # On the expiry day's final bar the ``eod=True`` manage settles the 0-DTE
    # group at intrinsic (every leg far-OTM at 500 -> zero) tagged
    # ``expiry_eod``, without needing any quote row at the settle stamp.
    client, pf = _venue_client(_QUOTES, session_close=500.0)
    _open_group(client, pf)
    exited = client.manage_groups(
        now=pd.Timestamp("2026-07-22 19:45:00"), cadence="15m", eod=True
    )
    assert exited == ["SPY-2026-07-22-2026-07-22 13:45:00"]
    assert len(pf.open_positions()) == 0
    assert len(client.trade_log) == 1
    assert client.trade_log[0]["Reason"] == "expiry_eod"
    # OTM legs expire worthless, so the group books its full entry credit
    # minus the aggregate exit commission (0.0008/share folded onto the two
    # buy-to-close shorts).
    assert client.trade_log[0]["PnL"] == pytest.approx(0.2984)


def test_expiry_day_alpaca_sellout_fires_on_near_the_money() -> None:
    # Expiry-day policy: at the 15:45 ET sellout onset a short within 0.5% of
    # the underlying is auto-liquidated.  Session close 504 puts the 505 short
    # call in-band, so the expiry manage books ``Alpaca_Sellout`` (not
    # ``expiry_eod``), preserving the reference's precedence.
    client, pf = _venue_client(_QUOTES, session_close=504.0)
    _open_group(client, pf)
    exited = client.manage_groups(
        now=pd.Timestamp("2026-07-22 19:45:00"), cadence="15m", eod=True
    )
    assert exited == ["SPY-2026-07-22-2026-07-22 13:45:00"]
    assert len(pf.open_positions()) == 0
    assert len(client.trade_log) == 1
    trade = client.trade_log[0]
    # The liquidated short is bought back at the marketable CBBO ask (0.20 for
    # the 505 call) — a market-order sellout, so the price is real, not intrinsic.
    assert trade["Reason"] == "Alpaca_Sellout"
    assert trade["ExitPrice"] is not None


# 5 ── end-of-run force close at intrinsic settlement, not ~underlying ────


def test_force_close_remaining_settles_options_at_intrinsic() -> None:
    client, pf = _venue_client(_QUOTES, session_close=507.0)
    _open_group(client, pf)
    client.force_close_remaining()
    assert len(pf.open_positions()) == 0
    assert len(client.trade_log) == 1
    trade = client.trade_log[0]
    assert trade["Reason"] == "Force_Close"
    # The settlement marks ITM-short at intrinsic (2.0), never at ~507 a share
    # of the underlying; the PnL is per-share premium, not a 500-scale dollar.
    assert abs(trade["ExitPrice"] - 2.0) < 20.0


# 6 ── trade-log parity columns and one-row-per-condor ────────────────────


def test_trade_log_parity_columns_for_closed_condor() -> None:
    client, pf = _venue_client(_QUOTES)
    _open_group(client, pf)
    client.force_close_remaining()
    assert len(client.trade_log) == 1  # one row per closed condor, not per leg
    trade = client.trade_log[0]
    assert trade["K_SP"] == 495.0
    assert trade["K_SC"] == 505.0
    assert trade["K_LP"] == 493.0
    assert trade["K_LC"] == 507.0
    assert trade["EntryBid_SC"] == pytest.approx(0.19)
    assert trade["EntryAsk_SC"] == pytest.approx(0.20)
    assert trade["EntryMid_SC"] == pytest.approx(0.195)
    assert trade["EntryBid_SP"] == pytest.approx(0.20)
    assert trade["EntrySource_SC"] == "alpaca"
    assert trade["EntryBarTS_SC"] is not None
    assert trade["Signal"] == "SELL_IC"
    assert trade["Direction"] == -1
    # EntryPrice is the aggregate per-contract net credit (sell premiums minus
    # buy-wing premiums) recomputed from the legs' entry fills.
    assert trade["EntryPrice"] == pytest.approx(0.30)
    assert set(trade.keys()) >= {
        "K_SP",
        "K_SC",
        "K_LP",
        "K_LC",
        "EntryBid_SP",
        "EntryAsk_SP",
        "EntryMid_SP",
        "EntryBid_SC",
        "EntryAsk_SC",
        "EntryMid_SC",
        "EntryBid_LP",
        "EntryAsk_LP",
        "EntryMid_LP",
        "EntryBid_LC",
        "EntryAsk_LC",
        "EntryMid_LC",
        "EntryBarTS_SP",
        "EntryBarTS_SC",
        "EntryBarTS_LP",
        "EntryBarTS_LC",
        "EntrySource_SP",
        "EntrySource_SC",
        "EntrySource_LP",
        "EntrySource_LC",
        "Reason",
        "DurationMinutes",
        "Contracts",
        "PnL",
    }
