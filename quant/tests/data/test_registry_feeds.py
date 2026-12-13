"""Data-source registry under ``feed`` keying (spec `data-access` registration).

Sources register by name with declared **feeds** (one ``(venue, symbol,
datatype, cadence)`` identity each) and are discovered by capability through
:func:`~quant.data.find_sources` — the feed identity replaces the deleted
subscription offer key. An unknown name fails loudly with the available names.
"""

from __future__ import annotations

import pandas as pd
import pytest

from quant.data import Feed, find_sources, get_datasource, register_datasource

SPY_BARS = Feed(symbol="SPY", venue="paper", cadence="1h")
QQQ_BARS = Feed(symbol="QQQ", venue="paper", cadence="1h")


def _factory(**kwargs):
    return object()


def test_register_and_discover_by_feed_offer() -> None:
    register_datasource("offer_source", _factory, offers=[SPY_BARS])
    register_datasource("other_source", _factory, offers=[])
    try:
        assert "offer_source" in find_sources(SPY_BARS)
        # A feed the source does not offer is not discoverable.
        assert "offer_source" not in find_sources(QQQ_BARS)
        # Unoffered (name-only) sources are not discoverable by capability.
        assert "other_source" not in find_sources(SPY_BARS)
    finally:
        # Leave the registry clean for other scenarios.
        from quant.data import _registry  # layering-ok (test internals)

        for name in ("offer_source", "other_source"):
            _registry._REGISTRY.pop(name, None)
            _registry._OFFERS.pop(name, None)


def test_tuples_still_accepted_as_offer_keys() -> None:
    # The 4-tuple key spelling remains legal (the feed key shape is the same
    # canonical (venue, symbol, datatype, cadence) identity).
    register_datasource("tuple_source", _factory, offers=[SPY_BARS.key()])
    try:
        assert "tuple_source" in find_sources(SPY_BARS)
    finally:
        from quant.data import _registry  # layering-ok (test internals)

        _registry._REGISTRY.pop("tuple_source", None)
        _registry._OFFERS.pop("tuple_source", None)


def test_builtin_backtest_resolves_by_name_with_feed_port() -> None:
    from quant.backtest.backtest_data_handler import BacktestDataHandler

    handler = get_datasource(
        "backtest",
        df_signals=pd.DataFrame(),
        df_manage=pd.DataFrame(),
        signal_interval="1d",
        manage_interval="1d",
    )
    assert isinstance(handler, BacktestDataHandler)
    # The resolved backtest handler serves the feed port contract.
    out = handler.get_data(SPY_BARS, "2025-01-01", "2025-01-10")
    assert out.empty  # no pre-loaded frame: an empty window, never a raise


def test_unknown_name_lists_available_sources() -> None:
    with pytest.raises(ValueError) as exc:
        get_datasource("nope")
    message = str(exc.value)
    assert "nope" in message
    assert "backtest" in message
    assert "alpaca" in message
