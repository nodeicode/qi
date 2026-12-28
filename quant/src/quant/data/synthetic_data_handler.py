"""Deterministic, offline bar source for demos and notebooks.

``SyntheticDataHandler`` is a self-contained ``get_data`` provider
that needs no network and no API keys: it generates an oscillating equity
series so a MA-cross style strategy actually crosses its windows and produces
signals.  It is the keyless way to stand up a backtest or a quick research
notebook against a live-looking bar stream without wiring in a broker.

Contract mirrors the canonical backtest fixtures: tz-naive UTC business-day
bars, sliced to ``[start, end]``, ``adjustment`` accepted and ignored (no
corporate actions on a synthetic series).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from quant.data._times import parse_naive_utc
from quant.data.subscription import Datatype, Subscription, resolve_offered


class SyntheticDataHandler:
    """Deterministic, offline bar source (no network, no keys)."""

    def __init__(self, days: int = 300) -> None:
        idx = pd.date_range("2023-06-01", periods=days, freq="B")
        close = 100.0 + 25.0 * np.sin(np.arange(len(idx)) / 12.0)
        self._df = pd.DataFrame(
            {
                "Open": close - 0.5,
                "High": close + 1.0,
                "Low": close - 1.0,
                "Close": close,
                "Volume": [1_000_000] * len(idx),
            },
            index=idx,
        )

    #: The series this fixture can answer.
    kinds: tuple[str, ...] = ("bars",)

    def datatype_for(self, subscription: Subscription) -> Datatype:
        """The bar shape this fixture serves for *subscription*."""
        return resolve_offered(self.kinds, subscription)

    def get_data(
        self,
        subscription: Subscription,
        start,
        end,
        *,
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """Fulfill a ``bars`` subscription over ``[start, end]``.

        The synthetic series is a single daily business-day frame, so a ``bars``
        subscription serves the ``[start, end]`` window of that frame with the
        canonical bar shape and naive-UTC normalization — the same typed shape
        the backtest root and the live handler emit.
        """
        datatype = self.datatype_for(subscription)
        # Canonicalize the caller's bounds the same way the live handler does:
        # a naive index compared against tz-aware caller bounds would raise
        # (or, worse, silently mis-slice) instead of slicing the window.
        s, e = parse_naive_utc(start, end)
        window = self._df.loc[(self._df.index >= s) & (self._df.index <= e)]
        return datatype.check(window)
