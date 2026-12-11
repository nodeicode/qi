"""CBBO option-quote snapshot column contract.

Pins the canonical column shape of the per-leg option-quote snapshot the
venue prices fills against. Pricing is deliberately NOT covered here: the
selection/assembly logic is exercised in ``test_option_data_handler``.
"""

from __future__ import annotations

from quant.data import BARS_COLUMNS, OPTION_QUOTE_COLUMNS


def test_option_quote_columns_canonical_shape() -> None:
    """The option-quote snapshot column contract is a fixed 8-column order."""
    assert len(OPTION_QUOTE_COLUMNS) == 8
    assert OPTION_QUOTE_COLUMNS == (
        "asof",
        "expiry",
        "strike",
        "option_kind",
        "bid",
        "ask",
        "mid",
        "spot",
    )
    # Snapshot, not a bar stream: BARS keeps its own canonical shape.
    assert "Volume" in BARS_COLUMNS and "Volume" not in OPTION_QUOTE_COLUMNS
