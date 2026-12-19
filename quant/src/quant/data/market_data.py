"""Provider-neutral market-data shapes for every datatype Qi can read.

A ``bars`` subscription is one datatype among several: strategies also need
quotes, option chains, depth-of-book snapshots, and multi-leg spread quotes.
This module fixes the canonical *output* shape for each datatype so an Alpaca
and a Databento handler return frames a strategy can consume without knowing
which provider answered. Provider differences that cannot be erased (Alpaca
has no historical option quotes, no Level-2 book, no futures) are declared as
capabilities and fail with :class:`DataCapabilityError` rather than silently
returning a differently-shaped frame.

Canonical conventions
---------------------
* Every time-series frame carries a tz-naive-UTC ``DatetimeIndex`` in
  microsecond units — the same convention bars already use.
* Column names are Title-case, matching ``BARS_COLUMNS``.
* ``OptionChainQuery`` is the one non-time-series request: it returns one row
  per contract with a ``Timestamp`` column and a ``RangeIndex``.
* Empty results still carry the canonical columns, so a strategy can inspect
  shape without special-casing an empty provider response.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass

import pandas as pd

from quant.data._times import assert_canonical_index, parse_naive_utc
from quant.data.subscription import Datatype
from quant.instruments import Instrument, OptionKind

# Canonical quote shape: a top-of-book snapshot or event.
QUOTE_COLUMNS: tuple[str, ...] = ("BidPrice", "AskPrice", "BidSize", "AskSize")

# Canonical order-book shape: long format, one row per side/level event.
# ``OrderCount`` is NaN when a provider publishes size but not order counts.
ORDER_BOOK_COLUMNS: tuple[str, ...] = (
    "Side",
    "Level",
    "Price",
    "Size",
    "OrderCount",
)

# Canonical option-chain shape. Fields a provider does not publish are NaN.
OPTION_CHAIN_COLUMNS: tuple[str, ...] = (
    "Underlying",
    "Symbol",
    "Expiration",
    "Strike",
    "OptionType",
    "BidPrice",
    "AskPrice",
    "BidSize",
    "AskSize",
    "LastPrice",
    "Volume",
    "OpenInterest",
    "ImpliedVolatility",
    "Delta",
    "Gamma",
    "Theta",
    "Vega",
    "Rho",
    "Timestamp",
)

# A spread is priced as a single synthetic quote; its shape is the quote shape.
SPREAD_COLUMNS: tuple[str, ...] = QUOTE_COLUMNS


class DataCapabilityError(ValueError):
    """Raised when a provider cannot fulfill a datatype/instrument combination.

    This is a capability boundary, not a transient failure: the provider is
    working correctly but does not publish the requested market data. Callers
    should treat it as a configuration error (choose another provider or
    datatype), never retry it.
    """


class UnsupportedDatatypeError(DataCapabilityError):
    """Raised when a handler only ships bars and receives another datatype."""


@dataclass(frozen=True)
class MarketDataCapabilities:
    """What one provider can honestly deliver, by datatype and instrument class.

    ``datatypes`` is the set the provider implements. ``max_order_book_depth``
    is the deepest simultaneous book it can publish (1 = top-of-book only).
    ``historical_quotes`` / ``historical_option_quotes`` /
    ``historical_option_chain`` distinguish historical replay from snapshot-only
    endpoints. ``spread_mode`` is ``"native"`` when the provider publishes
    spread instruments directly, ``"composed"`` when a spread must be priced
    from its legs, or ``"none"``.
    """

    provider: str
    datatypes: frozenset[Datatype]
    max_order_book_depth: int = 1
    historical_quotes: bool = True
    historical_option_quotes: bool = False
    historical_option_chain: bool = True
    spread_mode: str = "composed"

    def supports(
        self, datatype: Datatype, instrument: Instrument | None = None
    ) -> bool:
        """Return whether *datatype* is implemented for *instrument*.

        An optional instrument narrows the answer to the provider's asset-class
        coverage: Alpaca publishes equities and equity options but no futures,
        even though it implements every datatype the SDK ships.
        """
        if Datatype(datatype) not in self.datatypes:
            return False
        if instrument is None or self.provider != "alpaca":
            return True
        from quant.instruments import AssetClass  # noqa: PLC0415

        if instrument.asset_class is AssetClass.FUTURE:
            return False
        underlying = instrument.underlying
        return not (
            underlying is not None and underlying.asset_class is AssetClass.FUTURE
        )


@dataclass(frozen=True)
class OptionChainQuery:
    """One option-chain request, independent of provider endpoint spelling.

    ``underlying`` is a typed instrument (equity, future, or index). ``start`` /
    ``end`` bound the chain snapshot; for snapshot-only providers ``end`` is the
    as-of time. ``root`` overrides the provider's parent-symbol derivation for
    futures, where the contract root (``ES``) differs from a dated symbol.
    """

    underlying: Instrument
    start: str | pd.Timestamp | None = None
    end: str | pd.Timestamp | None = None
    expiration_gte: str | None = None
    expiration_lte: str | None = None
    strike_gte: float | None = None
    strike_lte: float | None = None
    option_kind: OptionKind | None = None
    limit: int | None = None
    root: str | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.underlying, Instrument):
            raise ValueError("OptionChainQuery requires a typed underlying Instrument")
        kind = self.option_kind
        if kind is not None and not isinstance(kind, OptionKind):
            object.__setattr__(self, "option_kind", OptionKind(kind))
        if self.limit is not None and self.limit <= 0:
            raise ValueError("OptionChainQuery.limit must be positive")

    @property
    def parent_symbol(self) -> str:
        """Databento-style parent symbol (``ROOT.OPT``) for the chain.

        A dated futures contract (``ESZ5``) is reduced to its product root
        (``ES``); a continuous contract (``ES.c.0``) keeps the part before the
        first dot. Pass ``root`` explicitly for symbols that do not follow the
        standard month-code suffix.
        """
        root = self.root or self.underlying.symbol.split(".")[0]
        match = re.match(r"^([A-Z]{1,3})(?:[FGHJKMNQUVXZ]\d{1,2})$", root.upper())
        if match is not None:
            root = match.group(1)
        return f"{root.upper()}.OPT"


def _empty_quote_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {column: pd.Series(dtype="float64") for column in QUOTE_COLUMNS},
        index=pd.DatetimeIndex([], tz=None, name=None),
    )


def _empty_book_frame() -> pd.DataFrame:
    frame = pd.DataFrame(
        {
            "Side": pd.Series(dtype="object"),
            "Level": pd.Series(dtype="int64"),
            "Price": pd.Series(dtype="float64"),
            "Size": pd.Series(dtype="float64"),
            "OrderCount": pd.Series(dtype="float64"),
        },
        index=pd.DatetimeIndex([], tz=None, name=None),
    )
    return frame[list(ORDER_BOOK_COLUMNS)]


def _empty_chain_frame() -> pd.DataFrame:
    frame = pd.DataFrame(
        {column: pd.Series(dtype="object") for column in OPTION_CHAIN_COLUMNS}
    )
    return frame[list(OPTION_CHAIN_COLUMNS)]


def _canonical_time_index(frame: pd.DataFrame, label: str) -> pd.DatetimeIndex:
    """Return *frame*'s index as a naive-UTC microsecond DatetimeIndex."""
    if not isinstance(frame.index, pd.DatetimeIndex):
        raise ValueError(f"{label} requires a DatetimeIndex, got {type(frame.index)}")
    idx = pd.DatetimeIndex(frame.index)
    if idx.tz is not None:
        idx = idx.tz_convert("UTC").tz_localize(None)
    return idx.as_unit("us")


def _require_columns(frame: pd.DataFrame, columns: Iterable[str], label: str) -> None:
    missing = [column for column in columns if column not in frame.columns]
    if missing:
        raise KeyError(f"{label} frame missing canonical columns: {missing}")


def normalize_quote_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Project *frame* onto :data:`QUOTE_COLUMNS` with a canonical index."""
    if frame is None or frame.empty:
        return _empty_quote_frame()
    _require_columns(frame, QUOTE_COLUMNS, "quote")
    out = frame.copy()
    out.index = _canonical_time_index(out, "quote")
    out = out[list(QUOTE_COLUMNS)].sort_index()
    out.index.name = None
    assert_canonical_index(out, allow_aware_daily=False)
    return out


def normalize_order_book_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Project *frame* onto :data:`ORDER_BOOK_COLUMNS` (long side/level rows)."""
    if frame is None or frame.empty:
        return _empty_book_frame()
    _require_columns(frame, ORDER_BOOK_COLUMNS, "order-book")
    out = frame.copy()
    out.index = _canonical_time_index(out, "order-book")
    out = out[list(ORDER_BOOK_COLUMNS)].sort_index()
    out["Side"] = out["Side"].astype(str).str.lower()
    out["Level"] = out["Level"].astype("int64")
    out.index.name = None
    assert_canonical_index(out, allow_aware_daily=False)
    return out


def normalize_option_chain_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Project *frame* onto :data:`OPTION_CHAIN_COLUMNS`.

    Timestamps are canonicalized row-wise (a chain is a cross-section, not a
    time series); missing optional fields are preserved as NaN.
    """
    if frame is None or frame.empty:
        return _empty_chain_frame()
    _require_columns(frame, OPTION_CHAIN_COLUMNS, "option-chain")
    out = frame.copy()
    if "Timestamp" in out.columns:
        stamps = pd.to_datetime(out["Timestamp"], utc=True, errors="coerce")
        out["Timestamp"] = pd.DatetimeIndex(stamps).tz_localize(None).as_unit("us")
    out = out[list(OPTION_CHAIN_COLUMNS)].reset_index(drop=True)
    out["OptionType"] = out["OptionType"].astype(str).str.lower()
    return out


def normalize_spread_frame(frame: pd.DataFrame) -> pd.DataFrame:
    """Project a composed spread quote onto :data:`SPREAD_COLUMNS`."""
    return normalize_quote_frame(frame)


def quote_at_end(frame: pd.DataFrame, end, *, tolerance: pd.Timedelta | None = None):
    """Return the last quote at-or-before *end*, or ``None``.

    Snapshot providers publish one quote; this selects it without requiring a
    caller to know whether the provider returned one row or a window.
    """
    if frame is None or frame.empty:
        return None
    at, _ = parse_naive_utc(end, end)
    stamp = pd.Timestamp(frame.index[-1])
    if tolerance is not None and at - stamp > tolerance:
        return None
    return frame.iloc[-1]


__all__ = [
    "OPTION_CHAIN_COLUMNS",
    "ORDER_BOOK_COLUMNS",
    "QUOTE_COLUMNS",
    "SPREAD_COLUMNS",
    "DataCapabilityError",
    "MarketDataCapabilities",
    "OptionChainQuery",
    "UnsupportedDatatypeError",
    "normalize_option_chain_frame",
    "normalize_order_book_frame",
    "normalize_quote_frame",
    "normalize_spread_frame",
    "quote_at_end",
]
