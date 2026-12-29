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
from quant.data import BARS_COLUMNS
from quant.data.synthetic_data_handler import SyntheticDataHandler
from quant.instruments import EquityInstrument

_SPY = EquityInstrument(symbol="SPY", venue="paper")
_WINDOW = ("2024-01-02", "2024-02-01")


def _bars_source() -> BacktestDataHandler:
    """A replay buffer seeded with one canonical daily bar."""
    idx = pd.date_range("2024-01-02", periods=2, freq="B")
    frame = pd.DataFrame(
        {"Open": 1.0, "High": 2.0, "Low": 0.5, "Close": 1.5, "Volume": 1000},
        index=idx,
    )
    source = BacktestDataHandler()
    # The same block under every cadence the parametrised parity test reads.
    for cadence in ("1d", "1h", "15m"):
        source.seed(_SPY, "bars", cadence, frame)
    return source


def _sources():
    return {
        "synthetic": SyntheticDataHandler(days=30),
        "backtest": _bars_source(),
    }


@pytest.mark.parametrize("cadence", ["1d", "1h", "15m"])
def test_both_roots_serve_the_same_columns(cadence: str) -> None:
    sources = _sources()
    served = {
        name: list(source.get_data(_SPY, "bars", cadence, *_WINDOW).columns)
        for name, source in sources.items()
    }
    first = next(iter(served.values()))
    for name, columns in served.items():
        assert columns == first, f"{name} disagrees on the bars columns"


def test_served_columns_are_the_canonical_block() -> None:
    for name, source in _sources().items():
        frame = source.get_data(_SPY, "bars", "1d", *_WINDOW)
        assert list(frame.columns) == list(BARS_COLUMNS), name


def test_raw_bars_is_a_kind_not_a_read_flag() -> None:
    """Unadjusted bars are a second series, so the kind names it.

    A source that serves both declares both kinds and resolves a distinct
    datatype for each; there is no ``adjustment`` argument on the read.
    """
    from quant.data.data_handler import AlpacaDataHandler

    assert set(AlpacaDataHandler.kinds) == {"bars", "raw_bars"}
    assert "adjustment" not in AlpacaDataHandler.get_data.__code__.co_varnames


def test_a_source_serving_one_kind_refuses_the_other() -> None:
    with pytest.raises(ValueError, match="raw_bars"):
        _sources()["synthetic"].get_data(_SPY, "raw_bars", "1d", *_WINDOW)
