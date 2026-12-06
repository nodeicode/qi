"""Dependency-free leaf enums shared across the primitives.

``Side`` and ``OrderPriceType`` used to be defined inline in ``portfolio.base``
and ``order`` respectively, where the genuine ``order`` <-> ``instruments``
runtime cycle forced those modules' only lazy / ``TYPE_CHECKING`` imports in the
tree. Home they are in a leaf with no ``quant`` imports, so order / instruments /
portfolio can all import them top-level and the static import graph stays
acyclic (there is nothing here to import back into).
"""

from enum import StrEnum


class Side(StrEnum):
    """Fill direction relative to the instrument (BUY adds to the long side)."""

    BUY = "BUY"
    SELL = "SELL"


class OrderPriceType(StrEnum):
    """Price context discriminator — whether the order carries a limit price."""

    MARKET = "MARKET"
    LIMIT = "LIMIT"
