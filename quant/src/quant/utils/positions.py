"""Shared position schema and builder — leaf home in ``quant.utils``.

Consumed by the backtest venue's execution client and the live layer
(``quant.live``) so every executor and the engine exchange one identical
schema. ``quant.utils`` is a leaf package — this module imports nothing from
``quant.core``.
"""

from __future__ import annotations

from typing import Any, TypedDict


class PositionDict(TypedDict, total=False):
    """Core position schema exchanged across engine and execution surfaces.

    Contains **only** the universal contract fields every position type uses.
    Strategy-specific extras ride the record as flat ``**extra`` keys — parity
    requires the data travel, not that this type know about it.  The shared
    typed IC envelope and its boundary validators were removed with the
    equity-only trim; cross-cutting code reads live positions only through the
    boundary check in ``quant.live.protocols`` (never ``cast``, never
    ``dict.get(..., 0)``).

    The only sanctioned ``*PositionDict`` subclass is the live layer's
    ``LivePositionDict`` (``quant.live.protocols``): it extends the shared
    contract with live-only execution/broker fields and is guarded at entry by
    ``is_live_position``. Do not add further subclasses; strategy fields
    belong in a strategy-local store, not on this dict.
    """

    # ── Universal fields (every position) ──
    EntryTime: Any
    EntryPrice: float
    EntryBasePrice: float
    UnderlyingEntryPrice: float
    Direction: int
    Signal: str
    Confidence: float
    StopLoss: float | None
    TakeProfit: float | None
    UseTrail: bool
    MaxHoldTime: int
    AssetType: str
    ATR: float
    # ── Live execution (optional) ──
    OrderId: str
    Ticker: str
    Qty: float
    Expiration: str
