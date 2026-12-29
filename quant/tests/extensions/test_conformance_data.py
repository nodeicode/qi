"""Data-port conformance suite (spec `data-access`; Data-source conformance).

Runs the read contract against both roots: a conforming source declares the kinds
it serves, resolves a read into the ``Datatype`` it will emit, and fulfills the
read with that datatype's columns and naive-UTC timestamps. A violating source
(no kind declaration, or a mis-shaped fulfillment) fails loudly rather than
silently risking backtest/live drift.
"""

from __future__ import annotations

import pandas as pd
import pytest

from quant.data import BARS_COLUMNS, validate_bars
from quant.instruments import EquityInstrument

from ._conformance import ROOTS, run_against_roots

_INSTRUMENT = EquityInstrument(symbol="SPY", venue="paper")
_READ = (_INSTRUMENT, "bars", "1d")


def conform(handler, root) -> None:
    # A conforming source declares what it can serve and emits the bar block.
    assert handler.kinds, f"{root.label}: data source must declare its kinds"

    df = handler.get_data(*_READ, "2024-01-02", "2024-01-10")
    assert set(BARS_COLUMNS).issubset(df.columns), (
        f"{root.label}: data source must return the columns its datatype declares"
    )
    idx = pd.DatetimeIndex(df.index)
    assert idx.tz is None, f"{root.label}: timestamps must be naive-UTC"


# ── adapters ───────────────────────────────────────────────────────────────
class ConformingDataHandler:
    """Declares a bars kind and fulfills it: canonical columns, naive-UTC."""

    kinds: tuple[str, ...] = ("bars",)

    def get_data(self, instrument, kind, cadence, start, end, use_cache=True):
        del use_cache
        if kind not in self.kinds:
            raise ValueError(f"serves {self.kinds}, got {kind!r}")
        idx = pd.to_datetime(["2024-01-02 14:00", "2024-01-03 14:00"])
        return pd.DataFrame(
            {
                "Open": [1.0, 2.0],
                "High": [1.5, 2.5],
                "Low": [0.8, 1.8],
                "Close": [1.2, 2.2],
                "Volume": [100, 200],
            },
            index=idx,
        )


class ViolatingDataHandler:
    """Declares nothing and serves a mis-shaped frame — must be rejected."""

    kinds: tuple[str, ...] = ()

    def get_data(self, instrument, kind, cadence, start, end, **kw):
        return pd.DataFrame({"Close": [1.0]})


# ── both roots ─────────────────────────────────────────────────────────────
def test_conforming_source_passes_on_both_roots() -> None:
    results = run_against_roots(lambda root: conform(ConformingDataHandler(), root))
    assert results == {"backtest": None, "live": None}


def test_violating_source_fails_loudly() -> None:
    for root in ROOTS:
        with pytest.raises((AssertionError, ValueError, KeyError)):
            conform(ViolatingDataHandler(), root)


def test_a_source_refuses_a_kind_it_does_not_serve() -> None:
    assert ConformingDataHandler().kinds == ("bars",)
    with pytest.raises(ValueError, match="quotes"):
        ConformingDataHandler().get_data(
            _INSTRUMENT, "quotes", "1d", "2024-01-02", "2024-01-10"
        )
