"""Live option execution on the Alpaca venue — one combo order, one MLEG.

Pins the new live option path: ONE multi-leg combo ``Order`` (``legs`` built
via ``make_combo``, carrying ``group_tag``/``roles``/``leg_set`` and the
fill-directive block) places exactly ONE 4-leg MLEG broker order. The
executor places the submitted legs as-is — it only confirms every submitted
leg has a live quote row (a missing leg aborts, never fabricates); strike
selection and the entry credit-band gate are decide-owned, so there is no
fill-time re-centering and no re-gate at the venue. Also covers the venue's
option-quote-surface exposure and expiry/EOD settlement. The Alpaca broker
client is a stub, so no network or credentials are exercised.
"""

from __future__ import annotations

import datetime
from types import SimpleNamespace

import pandas as pd

from quant.instruments import EquityInstrument, OptionInstrument, OptionKind
from quant.order import OrderLeg, make_combo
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
    """A deterministic quote source: one row per leg, keyed on the instrument.

    Keys each typed leg by its ``(option_kind, strike)`` facts and stamps the
    row exactly at the requested as-of — the venue's live quote-resolution
    seam, offline (option facts live on the instrument, never in the rows).
    """

    def __init__(self, quotes: dict[tuple[str, float], tuple[float, float]]) -> None:
        self._quotes = quotes

    def resolve(self, instrument, asof=None):
        quote = self._quotes.get(
            (instrument.option_kind.value, float(instrument.strike))
        )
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


def _combo_order():
    """One multi-leg combo entry order (sc/lc/sp/lp) with its directive block.

    The four ``OrderLeg`` entries carry the roles and the shared composite
    identity (``group_tag`` / ``leg_set`` / ``net_credit_target``) plus the
    venue's fill-directive block — every knob the live entry gate reads rides
    on the order, never on the strategy config.
    """
    roles = (
        ("sc", 505.0, OptionKind.CALL, Side.SELL),
        ("lc", 507.0, OptionKind.CALL, Side.BUY),
        ("sp", 495.0, OptionKind.PUT, Side.SELL),
        ("lp", 493.0, OptionKind.PUT, Side.BUY),
    )
    tag = "SPY-2026-07-22-2026-07-22 13:45:00"
    legs: list[OrderLeg] = []
    for role, strike, kind, side in roles:
        legs.append(OrderLeg(instrument=_opt(strike, kind), side=side, quantity=1.0))
    addon_data = {
        "group_tag": tag,
        "roles": [r for r, *_ in roles],
        "leg_set": dict(_LEG_SET),
        "net_credit_target": 0.255,
        # The submitted legs carry the final geometry (strikes, wing spread)
        # and the entry credit-band gate is decide-owned, so the directive
        # block holds only the venue's fill/settle convention knobs.
        "fill_step_pct": 0.10,
    }
    return make_combo(legs, strategy="ic_strategy", addon_data=addon_data)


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
            clients={"paper": stub},
            strategies=[_Strat()],
            portfolio=pf,
            option_quote_source=_StaticQuoteSource(quotes),
        ),
        pf,
    )


def test_single_mleg_order_for_composite_entries() -> None:
    """One combo submit places exactly one 4-leg MLEG order."""
    stub = _StubClient()
    client, pf = _client(stub)
    fill = client.submit(_combo_order())
    assert fill is not None, "combo entry must fill"
    # One broker order, four portfolio positions (the whole condor).
    assert len(stub.submitted) == 1
    assert len(pf.open_positions()) == 4
    req = stub.submitted[0]
    assert req.order_class.value == "mleg"
    assert len(req.legs) == 4
    # The shorts are sold, the wings bought, all in one combo.
    sides = {leg.side.value for leg in req.legs}
    assert sides == {"buy", "sell"}
    # Every open position carries its role and the shared group identity.
    assert {p.addon_data["role"] for p in pf.open_positions()} == {
        "sc",
        "lc",
        "sp",
        "lp",
    }


def test_fills_submitted_combo_outside_credit_band() -> None:
    """An out-of-band credit surface still fills — the gate is decide-owned."""
    rich = {
        ("call", 505.0): (0.80, 0.81),
        ("call", 507.0): (0.10, 0.11),
        ("put", 495.0): (0.80, 0.81),
        ("put", 493.0): (0.10, 0.11),
    }
    stub = _StubClient()
    client, pf = _client(stub, quotes=rich)
    # The credit-band gate ran in ``decide`` on the served quotes; the live
    # executor only prices and places the submitted legs, so a rich surface
    # still fills here (one MLEG, four positions) — never a re-gate.
    fill = client.submit(_combo_order())
    assert fill is not None
    assert len(stub.submitted) == 1
    assert len(pf.open_positions()) == 4


def test_missing_live_quote_aborts_entry() -> None:
    """No live quote surface -> entry aborts (no fabricated price, no order)."""
    stub = _StubClient()
    client, _pf = _client(stub, quotes={})  # no legs resolvable
    assert client.submit(_combo_order()) is None
    assert stub.submitted == []
    # Explicitly None source also aborts.
    no_src = LiveExecutionClient(
        clients={"paper": stub},  # type: ignore[invalid-argument-type]
        strategies=[_Strat()],
    )
    assert no_src.submit(_combo_order()) is None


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
