"""The datatype both roots resolve for one subscription (spec `data-access`).

A request names a kind; each source answers with the ``Datatype`` it serves. The
shape agreement that a module-level ``BARS_COLUMNS`` constant used to assert by
convention is checked here as a property: for one subscription, every source that
serves the kind must resolve an identical ``(kind, cadence, columns)``. A source
is free to declare its own shape, which is what lets a plugin add a kind without
an edit to this package — but two sources answering the *same* kind must agree,
or research and live would read different frames.
"""

from __future__ import annotations

import pandas as pd
import pytest

from quant.backtest.backtest_data_handler import BacktestDataHandler
from quant.data import Datatype, Subscription
from quant.data.synthetic_data_handler import SyntheticDataHandler
from quant.instruments import EquityInstrument

_SPY = EquityInstrument(symbol="SPY", venue="paper")


def _bars_source() -> BacktestDataHandler:
    """A replay buffer seeded with one canonical daily bar."""
    idx = pd.date_range("2024-01-02", periods=2, freq="B")
    frame = pd.DataFrame(
        {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 1000},
        index=idx,
    )
    source = BacktestDataHandler(pd.DataFrame(), pd.DataFrame(), "", "")
    source.seed(Subscription(_SPY, "bars", "1d"), frame)
    return source


def _sources():
    return {
        "synthetic": SyntheticDataHandler(days=30),
        "backtest": _bars_source(),
    }


@pytest.mark.parametrize("cadence", ["1d", "1h", "15m"])
def test_both_roots_resolve_the_same_datatype(cadence: str) -> None:
    sources = _sources()
    resolved = {
        name: source.datatype_for(Subscription(_SPY, "bars", cadence))
        for name, source in sources.items()
    }
    first = next(iter(resolved.values()))
    for name, datatype in resolved.items():
        assert datatype == first, f"{name} disagrees on the bars datatype"


def test_resolved_datatype_matches_the_built_in_shape() -> None:
    sub = Subscription(_SPY, "bars", "1d")
    for name, source in _sources().items():
        assert source.datatype_for(sub) == Datatype.resolve("bars", "1d"), name


def test_raw_bars_is_a_kind_not_a_read_flag() -> None:
    """Unadjusted bars are a second series, so the kind names it.

    A source that serves both declares both kinds and resolves a distinct
    datatype for each; there is no ``adjustment`` argument on the read.
    """
    from quant.data.data_handler import AlpacaDataHandler

    assert set(AlpacaDataHandler.kinds) == {"bars", "raw_bars"}
    # The resolution reads only the class-level kind declaration, so it needs no
    # broker credentials: build an instance without running the client setup.
    source = object.__new__(AlpacaDataHandler)
    bars = source.datatype_for(Subscription(_SPY, "bars", "15m"))
    raw = source.datatype_for(Subscription(_SPY, "raw_bars", "15m"))
    assert bars == Datatype.resolve("bars", "15m")
    assert raw == Datatype.resolve("raw_bars", "15m")
    assert bars.columns == raw.columns  # same block…
    assert bars != raw  # …but a different series
    assert "adjustment" not in AlpacaDataHandler.get_data.__code__.co_varnames


def test_a_source_serving_one_kind_refuses_the_other() -> None:
    sub = Subscription(_SPY, "raw_bars", "1d")
    with pytest.raises(ValueError, match="raw_bars"):
        _sources()["synthetic"].datatype_for(sub)
