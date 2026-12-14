r"""Declarative strategy surface on top of StrategyBase.

A strategy is *declare + fetch + react*: it declares typed instruments and a
venue, implements ``fetch`` (an async generator that pulls data through the
venue and yields one ``Delivered`` frame per decision), and a single author
body ``decide(data, portfolio)`` that BOTH generates entries and evaluates the
portfolio's existing open positions for exits. That one body replaces the
legacy two-half pipeline (separate indicator/signal/manage methods plus
engine-side exit evaluation) — that contracted surface no longer exists
anywhere in the SDK.

``decide`` returns a list of typed ``Order``\ s the strategy builds through
``make_order(instrument, …)`` (``quant.order``) — an exit or reduce is simply
an opposite-side ``Order`` sized by the author from the open position.
The strategy sizes from instrument contract facts + the portfolio — no
SDK-owned sizing exists on this surface.

``Strategy`` is a thin subclass of ``quant.core.StrategyBase`` kept under the
``quant.strategies`` terminal leaf so strategies import one base from the
strategies package; all construction validation (config type, missing
``fetch``/``decide``, unknown venue id) lives in ``StrategyBase``.
"""

from __future__ import annotations

from typing import Any, ClassVar

from quant.core.strategy import StrategyBase

__all__ = ["Strategy"]


class Strategy(StrategyBase):
    """Base for strategies written against the strategy-driven surface.

    Subclasses carry a ``config`` (a ``BaseStrategyConfig`` with declarative
    ``instruments`` / ``venue`` plus risk/execution fields), implement
    ``fetch`` (the strategy-authored data entry, an async generator over the
    venue) and ``decide`` (the author body), and inherit ``run`` — the one
    pipeline both environments drive.
    """

    name: str = ""
    config: Any = None
    instruments: ClassVar[list[Any]] = []
    venue: ClassVar[str] = ""
