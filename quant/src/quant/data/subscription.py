"""Typed data subscription surface.

A strategy states what it wants as a ``Subscription`` — an ``(instrument, kind,
cadence)`` request, strings only, so a config file can declare it and no strategy
imports a data type. A data source answers with the ``Datatype`` it actually
serves for that request: the same kind and cadence plus the columns it emits.

The split matters. The request is the contract both roots must honour; the
datatype is what a source declares about itself, resolved per request by
``DataSourceProtocol.datatype_for``. There is deliberately no module-level
constant for ``bars``: a partial copy of the shape in one importable place would
let a producer and a consumer agree only by convention on a module path, and a
mismatch would be silent. Resolution plus ``Datatype.check`` makes the shape a
property of the source and validates every frame against it, and the conformance
suite compares the datatypes both roots resolve for one subscription.
"""

from __future__ import annotations

from dataclasses import dataclass

import pandas as pd

from quant.instruments import Instrument

# The canonical column block per built-in kind. Private on purpose: sources read
# it through ``Datatype.resolve`` and strategies read it through the
# ``Delivered`` frame's datatype, so nothing outside this module keys on the
# tuple. A source serving a new kind constructs its own ``Datatype`` directly
# and needs no edit here.
_KIND_COLUMNS: dict[str, tuple[str, ...]] = {
    "bars": ("Open", "High", "Low", "Close", "Volume"),
    # Unadjusted bars are a second series, not a flag on the first: execution
    # prices in this space while signals read adjusted ``bars``.
    "raw_bars": ("Open", "High", "Low", "Close", "Volume"),
}


@dataclass(frozen=True, slots=True)
class Datatype:
    """What a data source actually serves for one subscription.

    ``kind`` and ``cadence`` repeat the request they answer (a source may
    normalize either), and ``columns`` is the block every frame of this type
    carries first. Produced by a source's ``datatype_for``, delivered to the
    decision body on ``Delivered.datatype``, and never imported as a constant by
    a strategy — which is what lets a plugin declare a kind without an edit to
    this package.
    """

    kind: str
    cadence: str
    columns: tuple[str, ...]

    @classmethod
    def resolve(cls, kind: str, cadence: str) -> Datatype:
        """The built-in shape for ``(kind, cadence)``, or ``ValueError``.

        A source whose kind is not built in constructs its ``Datatype``
        directly instead of calling this; only the kinds this package ships are
        resolvable by name.
        """
        try:
            columns = _KIND_COLUMNS[kind]
        except KeyError:
            raise ValueError(
                f"unknown data kind {kind!r}; built-in kinds: {sorted(_KIND_COLUMNS)}"
            ) from None
        return cls(kind=kind, cadence=cadence, columns=columns)

    def check(self, frame: pd.DataFrame) -> pd.DataFrame:
        """Validate *frame* against this datatype and order its columns.

        The frame MUST carry every column of this datatype — a source that drops
        one is broken and raises — and MAY carry any number of additional
        columns after them. Extras ride along in their own order and are never
        silently dropped: a feed's ``Raw_Close`` (the unadjusted close execution
        prices in, since signals read the adjusted one) and any column a future
        surface adds both survive without an edit here. Requiring a superset
        rather than an exact match is what keeps this function from being the
        list of every column any source might emit.

        A frame already in that shape is returned unchanged, so a read on the
        decision hot path is never a copy.
        """
        missing = [c for c in self.columns if c not in frame.columns]
        if missing:
            raise KeyError(
                f"{self.kind}@{self.cadence} frame missing columns: {missing}"
            )
        ordered = [*self.columns, *(c for c in frame.columns if c not in self.columns)]
        if tuple(frame.columns) == tuple(ordered):
            return frame
        return frame[ordered]


def resolve_offered(
    kinds: tuple[str, ...],
    subscription: Subscription,
) -> Datatype:
    """Resolve *subscription* for a source that serves *kinds*.

    One shared implementation so a source's ``datatype_for`` is a single call and
    the error names both what was asked for and what the source offers.
    """
    if subscription.kind not in kinds:
        raise ValueError(
            f"source serves kinds {sorted(kinds)}, got {subscription.kind!r}"
        )
    return Datatype.resolve(subscription.kind, subscription.cadence)


@dataclass(frozen=True)
class Subscription:
    """A declared ``(instrument, kind, cadence)`` data request.

    ``instrument`` is the typed instrument (symbol + venue), ``kind`` the series
    the caller wants (``"bars"``, ``"raw_bars"``, ``"quotes"``, …) and
    ``cadence`` its interval (``"1d"`` / ``"1h"`` / ``"15m"`` / ``"1m"``).
    ``key`` is the canonical identity that keys subscription buffers across
    backtest replay and the live stream.

    ``kind`` and ``cadence`` are plain strings with no import and no closed set:
    the request vocabulary belongs to the caller, and a source either serves a
    kind or refuses it. What the frame will contain is answered by the source's
    ``datatype_for``, not by this type.
    """

    instrument: Instrument
    kind: str
    cadence: str

    def __post_init__(self) -> None:
        if not isinstance(self.instrument, Instrument):
            raise ValueError("Subscription requires a typed Instrument")
        if not isinstance(self.kind, str) or not self.kind:
            raise ValueError("Subscription requires a non-empty kind string")
        if not isinstance(self.cadence, str) or not self.cadence:
            raise ValueError("Subscription requires a non-empty cadence string")

    def key(self) -> tuple[str, str, str, str]:
        """Canonical subscription identity ``(venue, symbol, kind, cadence)``."""
        return (
            self.instrument.venue,
            self.instrument.symbol,
            self.kind,
            self.cadence,
        )
