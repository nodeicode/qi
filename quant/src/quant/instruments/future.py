"""Future instrument — representable in v1, accounting deferred.

Futures are typed (a strategy can name one) so they are representable today,
but their accounting and execution semantics are not yet implemented; that
deferral is explicit so strategies can name futures without implying live P&L
support yet."""

from __future__ import annotations

from dataclasses import dataclass

from quant.instruments.base import AssetClass, Instrument, InstrumentClass


@dataclass(frozen=True)
class FutureInstrument(Instrument):
    asset_class: AssetClass = AssetClass.FUTURE
    instrument_class: InstrumentClass = InstrumentClass.FUTURE
    contract_month: str | None = None
