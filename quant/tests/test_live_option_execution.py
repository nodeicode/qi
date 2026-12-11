"""Live option execution on the Alpaca venue — single 4-leg MLEG iron-condor.

Pins the new live option path: the four per-leg ``submit`` calls for one
composite (shared ``group_tag``) place exactly ONE 4-leg MLEG order, gated
all-or-nothing over the live quote surface, with ``IC_RECENTER_AT_FILL``
re-snapping strikes off the live underlying mark. Also covers the venue's
option-quote-surface exposure and expiry/EOD settlement. The Alpaca broker
client is a stub, so no network or credentials are exercised.
"""

from __future__ import annotations

import datetime
from dataclasses import replace
from types import SimpleNamespace

import pandas as pd
import pytest

from quant.instruments import EquityInstrument, OptionInstrument, OptionKind
from quant.order import make_order
from quant.portfolio import Fill, Portfolio, Side
from quant.venue.alpaca import AlpacaVenue
from quant.venue.live import LiveExecutionClient

_EXPIRY = "2026-07-22"


class _StubClient:
    """A broker stub that records every submitted order and reconciles fully."""

    def __init__(self) -> None:
        self.submitted: list = []

    def get_order_by_id(self, order_id: str) -> dict:
        return {
            "id": order_id,
            "status": "filled",
            "filled_qty": 1,
            "filled_avg_price": 0.30,
        }

    def submit_order(self, req):
        self.submitted.append(req)
        return {"id": f"ic-{len(self.submitted)}", "status": "submitted"}


class _Strat:
    """A minimal strategy basket entry (name + broker client key + config)."""

    name = "ic_strategy"
    client_name = "paper"
    config: object | None = None


class _StaticQuoteSource:
    """A deterministic quote source returning one usable row per leg at any as-of."""

    def __init__(self, quotes: dict[tuple[str, float], tuple[float, float]]) -> None:
        self._quotes = quotes

    def resolve_rows(self, ticker, option_kind, expiry, strike, asof=None):
        del ticker, expiry
        quote = self._quotes.get((option_kind, float(strike)))
        if quote is None:
            return pd.DataFrame(columns=pd.Index(["bid", "ask", "mid", "timestamp"]))
        bid, ask = quote
        return pd.DataFrame(
            [{"bid": bid, "ask": ask, "mid": (bid + ask) / 2.0, "timestamp": asof}],
            columns=pd.Index(["bid", "ask", "mid", "timestamp"]),
        )


def _opt(strike: float, kind: OptionKind) -> OptionInstrument:
    return OptionInstrument(
        symbol=f"{'C' if kind is OptionKind.CALL else 'P'}{int(strike)}",
        venue="alpaca",
        underlying=EquityInstrument(symbol="SPY", venue="alpaca"),
        strike=strike,
        expiration=_EXPIRY,
        option_kind=kind,
    )


_LEG_SET = {"sc": 505.0, "lc": 507.0, "sp": 495.0, "lp": 493.0}


def _composite_orders():
    """Four single-leg composite entry orders sharing one group identity."""
    roles = (
        ("sc", 505.0, OptionKind.CALL, Side.SELL),
        ("lc", 507.0, OptionKind.CALL, Side.BUY),
        ("sp", 495.0, OptionKind.PUT, Side.SELL),
        ("lp", 493.0, OptionKind.PUT, Side.BUY),
    )
    tag = "SPY-2026-07-22-2026-07-22 13:45:00"
    orders = []
    for role, strike, kind, side in roles:
        base = make_order(_opt(strike, kind), side, 1, strategy="ic_strategy")
        orders.append(
            replace(
                base,
                addon_data={
                    "kind": "iron_condor",
                    "group_tag": tag,
                    "role": role,
                    "leg_set": dict(_LEG_SET),
                },
            )
        )
    return orders


_QUOTES = {
    ("call", 505.0): (0.19, 0.20),
    ("call", 507.0): (0.04, 0.05),
    ("put", 495.0): (0.20, 0.21),
    ("put", 493.0): (0.03, 0.04),
}


def _client(stub, quotes=_QUOTES, pf=None) -> tuple[LiveExecutionClient, Portfolio]:
    pf = pf or Portfolio(starting_equity=25_000.0)
    return (
        LiveExecutionClient(
            clients={"paper": stub},  # type: ignore[invalid-argument-type]
            strategies=[_Strat()],
            portfolio=pf,
            option_quote_source=_StaticQuoteSource(quotes),
        ),
        pf,
    )


def test_single_mleg_order_for_composite_entries() -> None:
    """Four per-leg submits place exactly one 4-leg MLEG order (dedup by group)."""
    stub = _StubClient()
    client, pf = _client(stub)
    for order in _composite_orders():
        fill = client.submit(order)
        assert fill is not None, f"leg {order.addon_data['role']} must fill"
    # One broker order, four portfolio positions (the whole condor).
    assert len(stub.submitted) == 1
    assert len(pf.open_positions()) == 4
    req = stub.submitted[0]
    assert req.order_class.value == "mleg"
    assert len(req.legs) == 4
    # The shorts are sold, the wings bought, all in one combo.
    sides = {leg.side.value for leg in req.legs}
    assert sides == {"buy", "sell"}


def test_all_or_nothing_gate_rejects_out_of_band_credit() -> None:
    """A surface outside the credit band rejects every leg, no order placed."""
    rich = {
        ("call", 505.0): (0.80, 0.81),
        ("call", 507.0): (0.10, 0.11),
        ("put", 495.0): (0.80, 0.81),
        ("put", 493.0): (0.10, 0.11),
    }
    stub = _StubClient()
    client, pf = _client(stub, quotes=rich)
    fills = [client.submit(o) for o in _composite_orders()]
    assert all(f is None for f in fills)
    assert stub.submitted == []
    assert pf.open_positions() == []


def test_missing_live_quote_aborts_entry() -> None:
    """No live quote surface -> entry aborts (no fabricated price, no order)."""
    stub = _StubClient()
    client, _pf = _client(stub, quotes={})  # no legs resolvable
    fills = [client.submit(o) for o in _composite_orders()]
    assert all(f is None for f in fills)
    assert stub.submitted == []
    # Explicitly None source also aborts.
    no_src = LiveExecutionClient(
        clients={"paper": stub},  # type: ignore[invalid-argument-type]
        strategies=[_Strat()],
    )
    assert no_src.submit(_composite_orders()[0]) is None


def test_recenter_at_fill_resnaps_strikes() -> None:
    """IC_RECENTER_AT_FILL re-snaps the 4 strikes off the live underlying mark."""
    _Strat.config = SimpleNamespace(
        IC_RECENTER_AT_FILL=True, IC_OFFSET=5, IC_WING=2, STRIKE_INCREMENT=1.0
    )
    rs = {
        ("call", 511.0): (0.19, 0.20),
        ("call", 513.0): (0.04, 0.05),
        ("put", 501.0): (0.20, 0.21),
        ("put", 499.0): (0.03, 0.04),
    }
    stub = _StubClient()
    client, _pf = _client(stub, quotes=rs)
    for order in _composite_orders():
        assert client.submit(order, reference_price=506.0) is not None
    assert len(stub.submitted) == 1
    symbols = {leg.symbol for leg in stub.submitted[0].legs}
    assert symbols == {
        "SPY260722C00511000",
        "SPY260722C00513000",
        "SPY260722P00501000",
        "SPY260722P00499000",
    }
    _Strat.config = None


def test_venue_exposes_option_quote_surface() -> None:
    """AlpacaVenue surfaces a quote source off its data handler's option client."""
    data_source = SimpleNamespace(option_historical_client="fake-option-client")
    venue = AlpacaVenue(data_source=data_source)  # type: ignore[invalid-argument-type]
    source = venue.option_quote_source()
    assert source is not None
    # No data handler with an option client -> no surface (aborts, never fabricates).
    assert AlpacaVenue(data_source=None).option_quote_source() is None


def test_settle_expired_flattens_past_expiry_position() -> None:
    """Expiry settlement books a closing fill for an already-expired option."""
    exp = OptionInstrument(
        symbol="SPY260722P00495000",
        venue="alpaca",
        underlying=EquityInstrument(symbol="SPY", venue="alpaca"),
        strike=495.0,
        expiration="2020-01-01",  # long past
        option_kind=OptionKind.PUT,
    )
    pf = Portfolio(starting_equity=25_000.0)
    pf.apply_fill(
        Fill(
            venue="alpaca",
            symbol=exp.symbol,
            side=Side.SELL,
            qty=1,
            price=0.20,
            strategy="ic_strategy",
            instrument=exp,
        )
    )
    stub = _StubClient()
    client, _pf = _client(stub, pf=pf)
    settled = client.settle_expired(now=datetime.datetime(2026, 7, 22, 19, 45))
    assert settled == [exp.symbol]
    assert pf.open_positions() == []


def test_settle_expired_eod_bar_on_expiry_day() -> None:
    """An expiry-day option settles at/after the 15:30 ET EOD bar, not before."""
    exp = OptionInstrument(
        symbol="SPY260722P00495000",
        venue="alpaca",
        underlying=EquityInstrument(symbol="SPY", venue="alpaca"),
        strike=495.0,
        expiration="2026-07-22",
        option_kind=OptionKind.PUT,
    )

    def _open() -> Portfolio:
        pf = Portfolio(starting_equity=25_000.0)
        pf.apply_fill(
            Fill(
                venue="alpaca",
                symbol=exp.symbol,
                side=Side.SELL,
                qty=1,
                price=0.20,
                strategy="ic_strategy",
                instrument=exp,
            )
        )
        return pf

    before, before_pf = _client(_StubClient(), pf=_open())
    assert before.settle_expired(now=datetime.datetime(2026, 7, 22, 13, 30)) == []
    assert len(before_pf.open_positions()) == 1  # before EOD, still open
    eod, eod_pf = _client(_StubClient(), pf=_open())
    assert eod.settle_expired(now=datetime.datetime(2026, 7, 22, 19, 45)) == [
        exp.symbol
    ]
    assert eod_pf.open_positions() == []
