"""Typed instruments — one of the closed 8 primitives Qi counts on.

Qi exposes a closed, counted set of 8 primitives (venue, portfolio, position,
instrument, observability, config, data, engine — see ``docs/primitives.md``)
whose membership is derived by test. Instrument types unify in one glossary
set so the instrument vocabulary is the same in research, backtest, and live;
that unification is what keeps a string anywhere acceptable and a typed
instrument everywhere comparable.

A single correctly-seeded hierarchy (base + ``instrument_class`` discriminator
+ ``underlying`` reference) keeps equity, futures, options, and options-on-
futures representable by construction. v1 ships full equity behavior; options
and futures are representable (thin, registrable types) but their accounting /
execution semantics are deferred to concept docs.
"""

from quant.instruments._registry import (
    equity_from_tickers,
    equity_instruments_from_config,
    instrument_class_for,
    register_instrument_class,
    resolve,
    validate_instrument,
)
from quant.instruments.base import AssetClass, Instrument, InstrumentClass
from quant.instruments.equity import EquityInstrument
from quant.instruments.future import FutureInstrument
from quant.instruments.option import OptionInstrument, OptionKind

__all__ = [
    "AssetClass",
    "EquityInstrument",
    "FutureInstrument",
    "Instrument",
    "InstrumentClass",
    "OptionInstrument",
    "OptionKind",
    "equity_from_tickers",
    "equity_instruments_from_config",
    "instrument_class_for",
    "register_instrument_class",
    "resolve",
    "validate_instrument",
]
