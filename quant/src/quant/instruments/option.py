"""Option instrument — representable in v1, accounting deferred.

Options are fully typed (their own instrument type a strategy can hold) so
they are representable today, but their accounting and execution semantics are
not yet implemented; that deferral is explicit so strategies can name options
without implying live P&L support yet.

An option's ``underlying`` points at another ``Instrument``; pointing it at a
``FutureInstrument`` yields an option-on-futures with no extra type or casing.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from quant.instruments.base import AssetClass, Instrument, InstrumentClass


class OptionKind(StrEnum):
    CALL = "call"
    PUT = "put"


# Canonical iron-condor leg roles, in the fixed order the venue prices them.
# ``sc``/``lc`` are call legs, ``sp``/``lp`` put legs; the two ``short`` legs
# (sc, sp) collect credit, the two ``long`` legs (lc, lp) pay debit.
IC_ROLES: tuple[str, ...] = ("sc", "lc", "sp", "lp")

# Static iron-condor geometry band shipped with the primitives: the sell legs
# sit ``IC_OFFSET`` from spot and the buy wings ``IC_WING`` further out, and an
# entry must collect net credit in ``[IC_MIN_CREDIT, IC_MAX_CREDIT]``.
# TODO(refit): the band is intentionally static — re-fit (offset, min-credit,
# max-credit) quarterly against the logged option-quote surface.
IC_OFFSET: float = 5.0
IC_WING: float = 2.0
IC_MIN_CREDIT: float = 0.13
IC_MAX_CREDIT: float = 0.38


def snap_ic_strikes(
    spot: float, offset: float, wing: float, increment: float = 1.0
) -> tuple[float, float, float, float]:
    """Return ``(K_lp, K_sp, K_sc, K_lc)`` snapped to *increment*.

    Geometry: short call ``K_sc = spot + offset``, long call ``K_lc = K_sc +
    wing``, short put ``K_sp = spot - offset``, long put ``K_lp = K_sp - wing``.
    This is the single strike-geometry definition shared by the strategy's
    decide and the venue's fill-time re-center, so decision and execution can
    never snap a condor differently.
    """

    def _snap(k: float) -> float:
        return round(round(k / increment) * increment, 2)

    k_sp = _snap(spot - offset)
    k_lp = _snap(k_sp - wing)
    k_sc = _snap(spot + offset)
    k_lc = _snap(k_sc + wing)
    return k_lp, k_sp, k_sc, k_lc


@dataclass(frozen=True)
class OptionInstrument(Instrument):
    asset_class: AssetClass = AssetClass.OPTION
    instrument_class: InstrumentClass = InstrumentClass.OPTION
    strike: float | None = None
    expiration: str | None = None
    option_kind: OptionKind | None = None
    exercise_style: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        # A free-standing option without an underlying is meaningless; the
        # boundary is enforced here (conformance) rather than mid-run.
        if not isinstance(self.underlying, Instrument):
            raise ValueError("OptionInstrument requires an `underlying` instrument")
        if self.strike is None:
            raise ValueError("OptionInstrument requires a strike")
        if self.expiration is None:
            raise ValueError("OptionInstrument requires an expiration")
        if self.option_kind is None:
            raise ValueError("OptionInstrument requires an option_kind")
