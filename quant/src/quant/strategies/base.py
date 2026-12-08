r"""Declarative strategy surface (spec `strategy-authoring`).

A strategy is *declare + react*: it declares typed instruments, typed data
subscriptions, and a venue, then implements a single author body
``decide(events, portfolio)`` that BOTH generates entries from the delivered
bars and evaluates the portfolio's existing open positions for exits. That one
body replaces the legacy two-half pipeline (separate indicator/signal/manage
methods plus engine-side exit evaluation) — that contracted surface no longer
exists anywhere in the SDK.

``decide`` returns a list of decision items: typed ``Order``\ s the strategy
builds through ``make_order(instrument, …)`` (``quant.order``), or exit intents for positions held
in the injected (read-only) portfolio. The strategy sizes from instrument
contract facts + the portfolio — no engine- or registry-owned sizing exists on
this surface. The 3-method contracted surface (separate indicator / signal /
manage methods) no longer exists anywhere in the SDK; every strategy uses this
one author body.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, ClassVar

from quant.portfolio.base import Position
from quant.venue import registered_venues, venue_registered

if TYPE_CHECKING:
    from quant.order import Order


@dataclass(frozen=True)
class ExitIntent:
    """One manage-pass exit request for a position held in the injected portfolio.

    The author body returns these alongside entry orders: each intent names
    the strategy owning the position and the open position itself (read from
    the injected ``portfolio``), plus an optional human-readable reason. The
    engine routes every returned intent to the venue — no engine-side
    evaluate_manage_exit machinery runs.
    """

    strategy: str
    position: Position
    reason: str = ""


class Strategy:
    """Base for strategies written against the declarative surface.

    Subclasses declare ``instruments`` (typed instruments), ``subscriptions``
    (``(instrument, datatype, cadence)`` tuples), and ``venue`` (a registered
    venue id), provide a ``config``, and override ``decide``. The engine drives
    ``decide`` over closed bars from the subscription buffers plus the injected
    read-only portfolio.
    """

    #: Human-readable strategy name (registry key / log prefix).
    name: str = ""
    #: Strategy-owned config carrying risk/execution fields for the author.
    config: Any = None
    #: Declared typed instruments the strategy trades.
    instruments: ClassVar[list[Any]] = []
    #: Declared data subscriptions ``(instrument, datatype, cadence)``.
    subscriptions: ClassVar[list[Any]] = []
    #: Declared venue id the strategy's orders route to.
    venue: ClassVar[str] = ""

    def __init__(self) -> None:
        """Validate the declared venue id at construction.

        A non-empty ``venue`` (from the class attribute or, failing that, the
        strategy's ``config.venue``) must be a registered venue id; an unknown
        id is rejected here with a readable error listing the registered ids.
        Venues are resolved (wired) later, at execution time.
        """
        venue = getattr(self, "venue", "") or getattr(
            getattr(self, "config", None), "venue", ""
        )
        if venue and not venue_registered(venue):
            raise ValueError(
                f"Strategy {type(self).__name__!r} declares unknown venue "
                f"{venue!r}; registered venues: {registered_venues()}"
            )

    def decide(self, events, portfolio) -> list[Order | ExitIntent]:
        """Author body: generate entries and evaluate positions for exits.

        ``events`` are closed bars delivered for the strategy's subscriptions;
        ``portfolio`` is the injected read-only portfolio holding this
        strategy's open positions. Returns a list of typed ``Order``/exit
        intents (empty = do nothing).
        """
        raise NotImplementedError(
            f"Strategy {type(self).__name__!r} must implement decide(events, portfolio)"
        )
