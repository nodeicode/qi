"""OptionBarQuoteSource contract tests (offline, on a synthetic-owned cache).

The source is the backtest's real-quote seam, so its contract has to hold
exactly: resolve strictly at-or-before the instant, serve the finest cached
cadence available, treat an unheld contract as missing (never a fallback price),
and refuse rows older than the staleness bound. These tests build a tiny option
cache on disk with the same public commit API the market-data path uses, so the
catalog/partition/read path is exercised for real.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pyarrow as pa
import pytest

from quant.data.cache import ArrowIpcCache, CacheKey, SimpleDatasetSpec
from quant.data.options import (
    CbboQuoteMissingError,
    OptionBarQuoteSource,
    resolve_option_quotes,
)
from quant.instruments import EquityInstrument, OptionInstrument, OptionKind

_SPEC = SimpleDatasetSpec(
    "option_bars", "timestamp", ("timestamp",), ("timestamp", "bid", "ask")
)
_UNDERLYING = EquityInstrument(symbol="SPY", venue="backtest")


def _leg(strike: float, kind: OptionKind, expiration: str = "2026-08-21"):
    return OptionInstrument(
        symbol=f"{'C' if kind is OptionKind.CALL else 'P'}{int(strike)}",
        venue="backtest",
        underlying=_UNDERLYING,
        strike=strike,
        expiration=expiration,
        option_kind=kind,
    )


def _put_series(
    cache_root: Path,
    strike: float,
    kind: OptionKind,
    rows: list[tuple[str, float, float]],
    *,
    interval: str = "cbbo-1m",
) -> None:
    """Write one contract's quote rows (``[(timestamp, bid, ask), ...]``)."""
    cache = ArrowIpcCache(cache_root)
    key = CacheKey.build(
        dataset="option_bars",
        provider="market",
        asset_class="option",
        instrument={
            "ticker": "SPY",
            "expiration": "2026-08-21",
            "option_type": kind.value.upper(),
            "strike": strike,
        },
        interval=interval,
    )
    frame = pd.DataFrame(
        {
            "timestamp": [pd.Timestamp(ts, tz="UTC") for ts, _b, _a in rows],
            "bid": [float(b) for _t, b, _a in rows],
            "ask": [float(a) for _t, _b, a in rows],
            "mid": [(float(b) + float(a)) / 2.0 for _t, b, a in rows],
        }
    )
    cache.commit_timeseries(
        key,
        _SPEC,
        pa.Table.from_pandas(frame, preserve_index=False),
        [(frame["timestamp"].min(), frame["timestamp"].max())],
    )


def test_resolve_is_causal_and_selects_the_newest_at_or_before(tmp_path: Path) -> None:
    _put_series(
        tmp_path,
        770.0,
        OptionKind.CALL,
        [
            ("2026-08-21 14:00", 0.10, 0.11),
            ("2026-08-21 14:15", 0.12, 0.13),
            ("2026-08-21 14:30", 0.99, 1.00),  # future relative to the lookup
        ],
    )
    source = OptionBarQuoteSource(tmp_path)
    rows = source.resolve(
        _leg(770.0, OptionKind.CALL), pd.Timestamp("2026-08-21 14:15")
    )

    assert list(rows["timestamp"]) == [
        pd.Timestamp("2026-08-21 14:00", tz="UTC"),
        pd.Timestamp("2026-08-21 14:15", tz="UTC"),
    ]
    # The shared resolver picks the at-or-before row: never the future print.
    quote = resolve_option_quotes(
        [_leg(770.0, OptionKind.CALL)],
        pd.Timestamp("2026-08-21 14:15"),
        quote_source=source,
    )
    resolved = quote[_leg(770.0, OptionKind.CALL)]
    assert resolved.bid == pytest.approx(0.12)
    assert resolved.ask == pytest.approx(0.13)


def test_unheld_contract_resolves_empty_and_aborts_the_fill(tmp_path: Path) -> None:
    _put_series(tmp_path, 770.0, OptionKind.CALL, [("2026-08-21 14:00", 0.1, 0.2)])
    source = OptionBarQuoteSource(tmp_path)
    missing = _leg(999.0, OptionKind.CALL)
    assert source.resolve(missing, pd.Timestamp("2026-08-21 14:15")).empty
    with pytest.raises(CbboQuoteMissingError):
        resolve_option_quotes(
            [missing], pd.Timestamp("2026-08-21 14:15"), quote_source=source
        )


def test_equity_lookups_are_empty_because_bars_are_the_spot_source(
    tmp_path: Path,
) -> None:
    _put_series(tmp_path, 770.0, OptionKind.CALL, [("2026-08-21 14:00", 0.1, 0.2)])
    source = OptionBarQuoteSource(tmp_path)
    rows = source.resolve(_UNDERLYING, pd.Timestamp("2026-08-21 14:15"))
    assert rows.empty


def test_staleness_bound_rejects_an_old_print(tmp_path: Path) -> None:
    _put_series(tmp_path, 770.0, OptionKind.CALL, [("2026-08-21 14:00", 0.1, 0.2)])
    fresh = OptionBarQuoteSource(tmp_path, max_age_seconds=60.0)
    assert fresh.resolve(
        _leg(770.0, OptionKind.CALL), pd.Timestamp("2026-08-21 14:15")
    ).empty
    relaxed = OptionBarQuoteSource(tmp_path, max_age_seconds=None)
    assert not relaxed.resolve(
        _leg(770.0, OptionKind.CALL), pd.Timestamp("2026-08-21 14:15")
    ).empty


def test_finest_cached_cadence_wins(tmp_path: Path) -> None:
    # Both cadences are cached for the same contract; the second-resolution
    # series is what the source serves.
    _put_series(tmp_path, 770.0, OptionKind.CALL, [("2026-08-21 14:00", 0.1, 0.2)])
    _put_series(
        tmp_path,
        770.0,
        OptionKind.CALL,
        [("2026-08-21 14:00:05", 0.5, 0.6)],
        interval="cbbo-1s",
    )
    source = OptionBarQuoteSource(tmp_path)
    rows = source.resolve(
        _leg(770.0, OptionKind.CALL), pd.Timestamp("2026-08-21 14:00:10")
    )
    assert list(rows["bid"]) == [0.5]


def test_absent_cache_reports_unavailable_and_never_fabricates(tmp_path: Path) -> None:
    source = OptionBarQuoteSource(tmp_path / "nope")
    assert source.available() is False
    assert source.resolve(
        _leg(770.0, OptionKind.CALL), pd.Timestamp("2026-08-21")
    ).empty


def test_fill_clock_quote_is_the_row_the_fill_uses(tmp_path: Path) -> None:
    # Two-sided quotes exist right up to the fill clock; the selected row is the
    # latest at-or-before it, so the decision and the fill read one quote.
    _put_series(
        tmp_path,
        770.0,
        OptionKind.CALL,
        [
            ("2026-08-21 14:14", 0.04, 0.05),
            ("2026-08-21 14:15", 0.06, 0.07),
            ("2026-08-21 14:16", 0.08, 0.09),
        ],
    )
    source = OptionBarQuoteSource(tmp_path)
    quote = resolve_option_quotes(
        [_leg(770.0, OptionKind.CALL)],
        pd.Timestamp("2026-08-21 14:15"),
        quote_source=source,
    )[_leg(770.0, OptionKind.CALL)]
    assert (quote.bid, quote.ask) == (0.06, 0.07)
    assert quote.ts_used.startswith("2026-08-21T14:15")
