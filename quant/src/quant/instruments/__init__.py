"""Typed instruments — one of the closed 8 primitives Qi counts on.

Qi exposes a closed, counted set of 8 primitives (venue, portfolio, position,
instrument, observability, config, data, engine — see ``docs/primitives.md``)
whose membership is derived by test. Instrument types unify in one glossary
set so the instrument vocabulary is the same in research, backtest, and live.
Ticker string sugar is limited to the resolver conveniences (``resolve`` /
``equity_from_tickers``): a ``Subscription`` or an ``Order`` must carry a typed
instrument (both reject a bare string), so callers resolve a ticker to a typed
instrument before constructing either.

A single correctly-seeded hierarchy (base + ``instrument_class`` discriminator
+ ``underlying`` reference) keeps equity, futures, options, and options-on-
futures representable by construction. v1 ships full equity behavior; options
and futures are representable (thin, registrable types) but their accounting /
execution semantics are deferred to concept docs.
"""

from quant.instruments._registry import (
    equity_from_tickers,
    instrument_class_for,
    register_instrument_class,
    resolve,
    validate_instrument,
)
from quant.instruments.base import AssetClass, Instrument, InstrumentClass
from quant.instruments.equity import EquityInstrument
from quant.instruments.future import FutureInstrument
from quant.instruments.option import (
    IC_MAX_CREDIT,
    IC_MIN_CREDIT,
    IC_OFFSET,
    IC_ROLES,
    IC_WING,
    OptionInstrument,
    OptionKind,
    snap_ic_strikes,
)

__all__ = [
    "IC_MAX_CREDIT",
    "IC_MIN_CREDIT",
    "IC_OFFSET",
    "IC_ROLES",
    "IC_WING",
    "AssetClass",
    "EquityInstrument",
    "FutureInstrument",
    "Instrument",
    "InstrumentClass",
    "OptionInstrument",
    "OptionKind",
    "equity_from_tickers",
    "instrument_class_for",
    "register_instrument_class",
    "resolve",
    "snap_ic_strikes",
    "validate_instrument",
]
