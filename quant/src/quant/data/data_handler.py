# Alpaca-py imports
import asyncio
import logging
import os
import threading
import time
import warnings
from collections import deque
from collections.abc import AsyncIterator
from pathlib import Path
from typing import ClassVar

import databento as db
import pandas as pd
from alpaca.data.enums import Adjustment, DataFeed
from alpaca.data.historical import OptionHistoricalDataClient, StockHistoricalDataClient
from alpaca.data.requests import (
    StockBarsRequest,
)
from alpaca.data.timeframe import TimeFrame, TimeFrameUnit
from alpaca.trading.requests import GetOptionContractsRequest
from dotenv import load_dotenv

from quant.data.ws import (
    BarSource,
    BarWorker,
    MemBarsAggregator,
    SettledBar,
    build_bar_source,
)
from quant.utils.time import (
    _ET,
    INTERVAL_ALIASES,
    EquitySessionClock,
    _interval_timedelta,
    closed_bar_asof,
)

from ._frames import closed_window
from ._times import assert_canonical_index, parse_naive_utc
from .bars import validate_bars
from .cache.paths import resolve_cache_root
from .cache.stock import StockDataCache

logging.getLogger(__name__).addHandler(logging.NullHandler())

# US-equity session clock: resolves the first decision bar of the next trading
# day (09:30 ET) for the MemBars session-open edge-wait (see
# ``AlpacaDataHandler._mem_is_due_next_bar``). Futures' continuous 18:00 ET
# sessions differ, but a mismatch only widens the bounded wait, never serves
# wrong data (falls through to REST after the edge deadline).
_SESSION = EquitySessionClock()

# Canonical lower->Title column rename for raw/vendor OHLCV bars (the live,
# backtest, and cache shapes all pivot low/high/low/close/volume into the
# canonical Title-case bar block at the handler boundary). Defined once here
# so every fetch/cache/repair path shares a single map instead of re-declaring.
_BARS_RENAME: dict[str, str] = {
    "open": "Open",
    "high": "High",
    "low": "Low",
    "close": "Close",
    "volume": "Volume",
}


def _extend_window(window: pd.DataFrame, bar: SettledBar) -> pd.DataFrame:
    """Append one settled bar to a rolling decision window.

    The row is built in the canonical bar shape (and carries the ``symbol``
    column the store serves), so an extended window is indistinguishable from a
    freshly read one.
    """
    values: dict[str, list] = {
        "Open": [bar.open],
        "High": [bar.high],
        "Low": [bar.low],
        "Close": [bar.close],
        "Volume": [bar.volume],
    }
    if "symbol" in window.columns:
        values["symbol"] = [bar.symbol.upper()]
    row = pd.DataFrame(
        values,
        index=pd.DatetimeIndex([bar.timestamp]).as_unit("us"),
    )
    extended = pd.concat([window, row])
    return extended[~extended.index.duplicated(keep="last")].sort_index()


class HistoricalDataCoverageError(RuntimeError):
    """Raised when requested market-data coverage cannot be completed exactly."""


class HistoricalDataFetchError(HistoricalDataCoverageError):
    """Raised when a provider failure would otherwise yield partial data."""


# Load environment variables from a .env at the repository root (four levels
# up from this module: quant/src/quant/data → qi/). Gitignored; credentials
# otherwise arrive via the process environment (e.g. a systemd EnvironmentFile
# or an injected secret). No warning at import — an absent .env is the normal
# case and env-set credentials still work.
_dotenv_path = Path(__file__).resolve().parents[4] / ".env"
if _dotenv_path.exists():
    load_dotenv(dotenv_path=_dotenv_path)

# =============================================================================
# Alpaca Data Handler
# =============================================================================


class AlpacaDataHandler:
    """
    Fetches underlying historical data from Alpaca or Databento with local caching support.
    """

    _MEM_EDGE_WAIT_S = 2.0  # max wait for the ws to bank the due decision bucket
    _MEM_HEAD_MERGE_WAIT_S = 0.5  # max wait for a worker-routed head merge to land
    _MEM_EDGE_POLL_S = 0.05  # poll cadence (50 ms); only runs on a due miss

    #: The series this source can answer: adjusted and unadjusted bars.
    kinds: tuple[str, ...] = ("bars", "raw_bars")

    #: Cadences the MemBars aggregator can bucket from the live minute stream.
    #: A read whose cadence is not in this set keeps the REST/cache path
    #: authoritative — no stream is started for it.
    _STREAM_INTERVALS = frozenset({"1m", "5m", "15m", "30m", "1h"})

    def __init__(
        self,
        cache_dir: str | None = None,
        provider: str = "alpaca",
        rate_limit_per_min: int = 200,
        clients: dict | None = None,
        logger: logging.Logger | None = None,
    ):
        # Data handler is data-only: broker auth lives on the venue's ``clients``
        # ledger, injected here only for option-data reads (e.g. expirations).
        self.clients: dict = clients if clients is not None else {}
        self.logger = logger or logging.getLogger(
            f"{__name__}.{self.__class__.__name__}"
        )
        if cache_dir is None:
            # Default to the machine-level cache root shared by all checkouts:
            # QI_CACHE_DIR env override, else ~/.qi/cache — never inside the
            # repository checkout, so worktrees/clones share one populated cache.
            cache_dir = str(resolve_cache_root())

        self.provider = provider

        if self.provider == "databento":
            api_key = os.getenv("DATABENTO_API_KEY")
            if not api_key:
                self.logger.warning(
                    "DATABENTO_API_KEY not found. Falling back to Alpaca."
                )
                self.provider = "alpaca"
            else:
                self.databento_client = db.Historical(key=api_key)

        self.stock_client = StockHistoricalDataClient(
            api_key=os.getenv("ALPACA_API_KEY", ""),
            secret_key=os.getenv("ALPACA_API_SECRET", ""),
        )

        if not os.getenv("ALPACA_API_KEY") or not os.getenv("ALPACA_API_SECRET"):
            self.logger.warning(
                "ALPACA_API_KEY or ALPACA_API_SECRET is missing! Data fetching will likely fail."
            )

        self.option_historical_client = OptionHistoricalDataClient(
            api_key=os.getenv("ALPACA_API_KEY", ""),
            secret_key=os.getenv("ALPACA_API_SECRET", ""),
        )

        # Initialize StockDataCache; the provider is part of the cache identity
        # so an Alpaca-populated cache can never satisfy a Databento request
        # (and vice versa) from the shared machine-level root.
        self._cache = StockDataCache(
            cache_dir=cache_dir, provider=self.provider, verbose=True
        )

        # Rate Limiting
        self.rate_limit_per_min = rate_limit_per_min
        self.request_timestamps = deque()

        # In-memory live bar store (read fast path). Keyed by (ticker, interval, adjustment).
        # Sole writer: BarWorker's thread when a stream is running, else the caller in
        # tests — readers only snapshot-slice (GIL-atomic), never mutate.
        self._bars = MemBarsAggregator()
        self._bar_worker: BarWorker | None = None
        self._bar_source: BarSource | None = None
        # Head-soundness verdict cache: (ticker, interval, adjustment) ->
        # (cov0_seen, allowed). The head span is immutable between seeds,
        # so the disk probe runs once per seed; the hot path is a lookup.
        self._mem_head_cache: dict = {}
        self._mem_head_lock = threading.RLock()
        # The currently-active stream basket (symbols, interval). Re-deriving
        # the basket compares against it, so an unchanged basket is a no-op.
        self._active_bar_stream: tuple[tuple[str, ...], str | None] | None = None

    def seed_mem_bars(self, ticker, interval, adjustment, frame, seed_end=None) -> None:
        """Seed one adjustment key from a REST frame (warmup hook). Off the decision
        path. Applied by the worker thread when a stream is running (single writer),
        synchronously otherwise (tests)."""
        frame = frame.copy()
        if self._bar_worker is not None:
            self._bar_worker.request_seed(ticker, interval, adjustment, frame, seed_end)
        else:
            self._bars.seed(ticker, interval, adjustment, frame, seed_end)

    def start_bar_stream(
        self,
        tickers,
        interval="15m",
        provider="alpaca",
        feed: DataFeed = DataFeed.DELAYED_SIP,
    ) -> None:
        """Start live minute-bar ingestion (trader startup): worker thread first so
        early minutes are never dropped, then the provider stream.

        ``feed`` selects the stream tier (default: free 15-min-delayed SIP; pass
        ``DataFeed.SIP``/``DataFeed.IEX`` for real-time).
        """
        if self._bar_worker is not None:
            return
        api_key = os.getenv("ALPACA_API_KEY", "")
        secret = os.getenv("ALPACA_API_SECRET", "")
        self._bar_worker = BarWorker(self._bars)
        self._bar_worker.start()
        self._bar_source = build_bar_source(
            provider,
            self._bar_worker,
            api_key=api_key,
            secret_key=secret,
            tickers=list(tickers),
            interval=interval,
            feed=feed,
        )
        self._bar_source.start()

    def _mem_serve_mode(
        self, cov1: pd.Timestamp, needed: pd.Timestamp, interval: str
    ) -> str:
        """How the MemBars fast path should answer the requested decision bar
        *needed* against the stored tail *cov1* — the single boundary decision:

        ``"serve"`` - banked (``needed <= cov1``), or a **never-banks** pre-open
          bar of the next session (a DATA_DELAY first-ask, e.g. 09:00/09:15 ET for
          ``delay=15m``). Regular Trading Hours (RTH) filtering means it can never bank, so the stored
          prior-day tail IS the fresh answer — serve it.
        ``"wait"``  - a real bar the stream is about to bank (next intraday
          bucket, or the next session's open bar): wait briefly, then serve.
        ``"miss"``  - anything else (same-session / deep misses): fall through to
          REST.
        """
        if needed <= cov1:
            return "serve"
        if needed == cov1 + _interval_timedelta(interval):
            return "wait"
        try:
            nxt = _SESSION.next_open_after(
                cov1
            )  # next session open (e.g. Tue 09:30 ET)
        except Exception:
            return "miss"
        if needed == nxt:
            return "wait"
        # Never-banks pre-open: same ET day as the next open, before its 09:30 open.
        # The ET-day check keeps a real same-session later bar out of "serve".
        try:
            n_et = needed.tz_localize("UTC").tz_convert(_ET)
            x_et = nxt.tz_localize("UTC").tz_convert(_ET)
            return (
                "serve"
                if n_et.date() == x_et.date() and n_et.hour * 60 + n_et.minute < 570
                else "miss"
            )
        except Exception:
            return "miss"

    def _mem_ensure_head(
        self, ticker: str, interval: str, adjustment: str, s0, cov0
    ) -> pd.Timestamp | None:
        """Return the store head to slice from for a request starting at *s0*
        (healing the store when the disk holds head rows the memory lacks), or
        None when a required heal could not land — caller falls through.

        The first-day RTH/cache clip legitimately starts memory before *s0*;
        serving from the stored head is identical to the disk answer ONLY when
        the disk has no rows in the head span either.  When it does (repair
        writes), the rows are merged in (worker-routed to preserve the
        single-writer contract) and the fresh head is returned.  The disk probe
        is memoized per (key, cov0): the head span is immutable between seeds,
        so the hot path pays a dict lookup, not a disk read.
        """
        if s0 >= cov0:
            return cov0
        key = (ticker, interval, adjustment)
        with self._mem_head_lock:
            seen, healed = self._mem_head_cache.get(key, (None, False))
            if seen == cov0 and healed:
                return cov0
        ci = f"{interval}_raw" if adjustment == "raw" else interval
        head = self._cache.get(ticker, s0, cov0, ci)
        disk_head = head if head is not None else pd.DataFrame()
        disk_had_head = not disk_head.empty
        if disk_had_head:
            disk_head = self._finalize_equity_index(
                disk_head.rename(columns=_BARS_RENAME),
                interval,
            )
            disk_had_head = not disk_head.empty
            if disk_had_head and not (disk_head.index < cov0).any():
                # Every disk row in the head span is extended-hours (or the
                # already-stored boundary): clamping at the stored head loses
                # nothing — memoize and serve.
                disk_had_head = False
        if disk_had_head:
            if self._bar_worker is not None and hasattr(
                self._bar_worker, "request_merge"
            ):
                self._bar_worker.request_merge(ticker, interval, adjustment, disk_head)
                deadline = time.perf_counter() + self._MEM_HEAD_MERGE_WAIT_S
                while time.perf_counter() < deadline:
                    time.sleep(0.001)
                    _cov0b, _ = self._bars.coverage(key)
                    if _cov0b is not None and _cov0b <= s0:
                        break
            else:
                self._bars.merge(ticker, interval, adjustment, disk_head)
        cov0b, _ = self._bars.coverage(key)
        with self._mem_head_lock:
            self._mem_head_cache[key] = (cov0b if cov0b is not None else cov0, True)
        if disk_had_head and (cov0b is None or cov0b == cov0):
            # Merge did not land within the bounded window — do not truncate.
            return None
        return cov0b if cov0b is not None else cov0

    def stop_bar_stream(self) -> None:
        """Stop ingestion; reads fall back to the REST/cache path until the next
        warmup seed + restart."""
        if self._bar_source is not None:
            self._bar_source.stop()
            self._bar_source = None
        if self._bar_worker is not None:
            self._bar_worker.stop()
            self._bar_worker = None

    def _ensure_stream(self, ticker: str, cadence: str) -> None:
        """Start the live delayed-SIP stream a read needs, if it is streamable.

        Provisioning is lazy and per read: a strategy names its series at the
        call site, so nothing is declared up front and there is no basket to
        reconcile. A read whose cadence this source can stream starts the stream
        once; an unchanged ``(tickers, interval)`` pair is a no-op, so N
        strategies reading the same series share one stream. Best-effort: a
        failed start leaves the REST/cache path authoritative.
        """
        interval = str(cadence).lower()
        if interval not in self._STREAM_INTERVALS:
            return
        desired = ((str(ticker).upper(),), interval)
        if desired == self._active_bar_stream:
            return
        self.stop_bar_stream()  # no-op when nothing active
        self._active_bar_stream = None
        try:
            self.start_bar_stream(tickers=list(desired[0]), interval=interval)
        except Exception as e:  # best-effort: HTTP/cache remains authoritative
            self.logger.warning("bar stream failed to start: %s", e)
            return
        self._active_bar_stream = desired

    def stop_streams(self) -> None:
        """Stop live ingestion (shutdown); reads fall back to REST/cache."""
        try:
            self.stop_bar_stream()
        except Exception as e:
            self.logger.warning("bar stream stop failed: %s", e)
        self._active_bar_stream = None

    def register_client(self, name: str, key: str, secret: str, paper: bool = True):
        """
        Registers a new TradingClient with the given credentials.
        """
        from alpaca.trading.client import (  # noqa: PLC0415
            TradingClient,  # heavy import — lazy
        )

        try:
            self.clients[name] = TradingClient(
                api_key=key, secret_key=secret, paper=paper
            )
            self.logger.info("Registered Trading Client: %s (Paper=%s)", name, paper)
        except Exception as e:
            self.logger.error("Failed to register client %s: %s", name, e)

    def _map_interval_to_timeframe(self, interval: str) -> TimeFrame:
        interval = interval.lower().replace("min", "m").replace("minute", "m")
        if interval in ["1m", "1"]:
            return TimeFrame.Minute
        elif interval in ["5m", "5"]:
            return TimeFrame(5, TimeFrameUnit.Minute)  # ty: ignore[invalid-argument-type]
        elif interval in ["15m", "15"]:
            return TimeFrame(15, TimeFrameUnit.Minute)  # ty: ignore[invalid-argument-type]
        elif interval in ["30m", "30"]:
            return TimeFrame(30, TimeFrameUnit.Minute)  # ty: ignore[invalid-argument-type]
        elif interval in ["1h", "60"]:
            return TimeFrame.Hour
        elif interval in ["3h", "120"]:
            return TimeFrame(3, TimeFrameUnit.Hour)  # ty: ignore[invalid-argument-type]
        elif interval in ["1d", "d"]:
            return TimeFrame.Day
        # Try to parse "Xm" or "Xh" (e.g. 2h/4h); unknown cadences are
        # rejected loudly rather than silently refetched as the wrong
        # timeframe (previously every unknown spelled 5-minute bars).
        if interval.endswith("m"):
            try:
                return TimeFrame(int(interval[:-1]), TimeFrameUnit.Minute)  # ty: ignore[invalid-argument-type]
            except ValueError:
                pass
        if interval.endswith("h"):
            try:
                return TimeFrame(int(interval[:-1]), TimeFrameUnit.Hour)  # ty: ignore[invalid-argument-type]
            except ValueError:
                pass
        raise ValueError(
            f"unsupported bar interval {interval!r}: the Alpaca REST handler "
            "serves minute / hour / day cadences only"
        )

    def _wait_for_rate_limit(self):
        now = time.time()
        # Remove timestamps older than 60s
        while self.request_timestamps and now - self.request_timestamps[0] > 60:
            self.request_timestamps.popleft()

        if len(self.request_timestamps) >= self.rate_limit_per_min:
            # Wait until the oldest expires
            sleep_time = 60 - (now - self.request_timestamps[0]) + 0.1  # buffer
            if sleep_time > 0:
                time.sleep(sleep_time)
            # Cleanup again after sleep
            now = time.time()
            while self.request_timestamps and now - self.request_timestamps[0] > 60:
                self.request_timestamps.popleft()

        self.request_timestamps.append(time.time())

    def _fetch_api_data(
        self,
        ticker: str,
        start: str,
        end: str,
        interval: str,
        adjustment: str = "all",
        use_cache: bool = False,
        cache_interval: str | None = None,
    ) -> pd.DataFrame:
        """Helper to fetch data from the configured provider."""
        adjustment = adjustment.lower()

        # Pre-process datetimes for consistent usage at the handler boundary.
        # ``parse_naive_utc`` keeps nanosecond precision (the coverage-gap
        # repair can create one-nanosecond boundaries; ``to_pydatetime()``
        # truncates those and leaves a permanent apparent cache hole).
        _ns_start, _ns_end = parse_naive_utc(start, end)
        # Cache coverage bounds are stored UTC-aware; localize the canonical
        # naive stamps once here (never re-derive tz semantics per call).
        req_start = _ns_start.tz_localize("UTC")
        req_end = _ns_end.tz_localize("UTC")

        if self.provider == "databento":
            df = self._fetch_from_databento(ticker, start, end, interval)
            # Databento caching logic
            if use_cache and cache_interval:
                if not df.empty:
                    self._cache.put(ticker, req_start, req_end, cache_interval, df)
                self._cache.update_coverage(ticker, cache_interval, req_start, req_end)
            return df

        # Alpaca logic
        timeframe = self._map_interval_to_timeframe(interval)

        # Determine if we should batch
        norm_interval = self._normalize_interval(interval)
        do_batch = norm_interval in ["1m", "5m", "15m", "30m"]

        # Define chunk size based on interval (approx 30 days)
        chunk_days = 30

        chunks = []
        if do_batch and (req_end - req_start).days > chunk_days:
            curr = req_start
            while curr < req_end:
                next_chunk = curr + pd.Timedelta(days=chunk_days)
                if next_chunk > req_end:
                    next_chunk = req_end
                chunks.append((curr, next_chunk))
                curr = next_chunk
        else:
            chunks = [(req_start, req_end)]

        all_dfs = []

        if len(chunks) > 1:
            self.logger.info(
                "Batching fetch for %s (%s to %s) into %d requests.",
                ticker,
                start,
                end,
                len(chunks),
            )

        for c_start, c_end in chunks:
            # Avoid empty chunks
            if c_start >= c_end:
                continue

            self._wait_for_rate_limit()

            if adjustment == "raw":
                adj_enum = Adjustment.RAW
            else:
                adj_enum = Adjustment.ALL

            if len(chunks) > 1:
                self.logger.debug("Fetching %s chunk: %s -> %s", ticker, c_start, c_end)
            else:
                self.logger.debug(
                    "Fetching data for %s from %s to %s at %s interval (%s)",
                    ticker,
                    c_start,
                    c_end,
                    interval,
                    adjustment,
                )

            req = StockBarsRequest(
                symbol_or_symbols=[ticker],
                timeframe=timeframe,
                start=c_start,
                end=c_end,
                adjustment=adj_enum,
            )
            try:
                bars_dict = self.stock_client.get_stock_bars(req)
                # Empty/missing ticker entries first (never index [0] before the
                # length check — that survived only via the swallowed IndexError
                # below): skip without recording coverage (an empty response may
                # be an error case and must not look fully covered).
                try:
                    bar_list = bars_dict[ticker]
                except KeyError:
                    bar_list = []
                if not bar_list:
                    continue
                if ticker != bar_list[0].symbol:
                    continue
                data = [
                    {
                        "symbol": x.symbol,
                        "timestamp": x.timestamp,
                        "open": x.open,
                        "high": x.high,
                        "low": x.low,
                        "close": x.close,
                        "volume": x.volume,
                    }
                    for x in bar_list
                ]

                df_chunk = pd.DataFrame(data)
                df_chunk = df_chunk.set_index("timestamp")

                # INCREMENTAL CACHING
                if use_cache and cache_interval:
                    if not df_chunk.empty:
                        self._cache.put(
                            ticker, c_start, c_end, cache_interval, df_chunk
                        )
                    self._cache.update_coverage(ticker, cache_interval, c_start, c_end)

                all_dfs.append(df_chunk)

            except Exception as e:
                error_message = str(getattr(e, "message", None) or e).casefold()
                if (
                    "subscription does not permit querying recent sip data"
                    in error_message
                ):
                    self.logger.error(
                        "Alpaca denied recent SIP data for %s (%s to %s): %s. "
                        "Refusing to return partial market data.",
                        ticker,
                        c_start,
                        c_end,
                        e,
                    )
                    raise HistoricalDataFetchError(
                        f"Alpaca SIP coverage unavailable for {ticker} "
                        f"[{c_start}, {c_end}]"
                    ) from e

                if isinstance(e, (KeyError, IndexError)):
                    # The response contained no bars for this symbol (omitted key
                    # or an empty list — the two shapes an empty Alpaca response
                    # can take).  Skip this chunk and do NOT record cache
                    # coverage: an empty response may be an error case and must
                    # never make the range look fully covered.
                    continue

                self.logger.error(
                    "Error fetching chunk %s-%s for %s: %s", c_start, c_end, ticker, e
                )
                # Do not return a partial series or record coverage after a provider
                # failure.  A partial underlying series changes signal and breach
                # timing just as materially as a stale option quote.
                raise HistoricalDataFetchError(
                    f"Alpaca fetch failed for {ticker} [{c_start}, {c_end}]"
                ) from e

        if not all_dfs:
            return pd.DataFrame()

        final_df = pd.concat(all_dfs)
        # Remove duplicates — keep='last' for consistency with cache
        # read from the Arrow cache and merge below, so the same row
        # always wins regardless of code path.
        final_df = final_df[~final_df.index.duplicated(keep="last")]
        final_df = final_df.sort_index()

        final_df = final_df.rename(columns=_BARS_RENAME)

        return final_df

    # Intervals that represent intraday (sub-daily) data
    _INTRADAY_INTERVALS: ClassVar[frozenset[str]] = frozenset(
        {"1m", "5m", "15m", "30m", "60m", "1h", "2h", "4h"}
    )

    def _filter_market_hours(self, df: pd.DataFrame, interval: str) -> pd.DataFrame:
        """Filter intraday data to regular US market hours (9:30-16:00 ET).

        Handles DST automatically via tz_convert to America/New_York.
        Daily and higher intervals pass through unfiltered.
        Cache stores all data (including extended hours) — filtering is output-only.
        """
        if df.empty or interval not in self._INTRADAY_INTERVALS:
            return df
        if not isinstance(df.index, pd.DatetimeIndex):
            return df
        if df.index.tz is not None:
            _et = df.index.tz_convert("America/New_York")
        else:
            _et = df.index.tz_localize("UTC").tz_convert("America/New_York")
        _et_hour: pd.Index = _et.hour  # type: ignore[attr-defined]  # DatetimeIndex has .hour
        _et_minute: pd.Index = _et.minute  # type: ignore[attr-defined]  # DatetimeIndex has .minute
        _et_min = _et_hour * 60 + _et_minute
        return df[(_et_min >= 570) & (_et_min < 960)]  # 9:30-16:00 ET

    def _finalize_equity_index(self, df: pd.DataFrame, interval: str) -> pd.DataFrame:
        """Apply RTH filter and return intraday indexes as UTC-naive.

        Daily bars keep vendor timezone (typically UTC-aware) so strategies can
        map to ET session dates via ``to_et_session_midnight``.  Intraday bars
        are normalized to UTC-naive (naive == UTC wall clock) at the handler
        boundary so consumers do not re-localize.
        """
        df = self._filter_market_hours(df, interval)
        if df.empty or interval not in self._INTRADAY_INTERVALS:
            return df
        if not isinstance(df.index, pd.DatetimeIndex):
            return df
        # Rebuild as DatetimeIndex so type checkers see .tz (copy().index is Index).
        idx = pd.DatetimeIndex(df.index)
        if idx.tz is None:
            idx = idx.tz_localize("UTC")
        else:
            idx = idx.tz_convert("UTC")
        out = df.copy()
        out.index = pd.DatetimeIndex(idx.tz_localize(None)).as_unit("us")
        assert_canonical_index(out, allow_aware_daily=False)
        return out

    def _normalize_interval(self, interval: str) -> str:
        """Normalize interval string to a standard format."""
        interval = interval.lower().replace("minute", "m").replace("min", "m")
        canonical = INTERVAL_ALIASES.get(interval)
        if canonical is not None:
            return canonical
        if interval in ("d", "1d"):
            return "1d"
        return interval

    def get_historical_data(
        self,
        ticker: str,
        start: str,
        end: str,
        interval: str,
        use_cache=True,
        adjustment="all",
    ) -> pd.DataFrame:
        """
        Get historical data with caching support.

        Args:
            ticker: Symbol to fetch data for
            start: Start date/time
            end: End date/time
            interval: Data interval (1m, 5m, 15m, 1h, 1d)
            use_cache: Whether to use cached data (default: True)
            adjustment: 'all' (split/div adjusted) or 'raw' (unadjusted)

        Returns:
            DataFrame with historical price data
        """
        # Normalize interval for consistent caching
        interval = self._normalize_interval(interval)
        adjustment = adjustment.lower()

        # Preserve sub-microsecond boundaries used by Arrow coverage repair.
        start_dt = pd.Timestamp(start)
        end_dt = pd.Timestamp(end)

        # ── MemBars fast path (live) ──────────────────────────────────────────
        # Fully-covered windows are served straight from the in-memory store, skipping
        # the Arrow stock_cache read, deserialization and re-normalization entirely.
        # Store rows are output-shaped (RTH-filtered, UTC-naive, Title cols + symbol),
        # so the slice is the final result.  Envelope-only coverage: interior gaps
        # are served as-is (REST parity) and select_signal_row holds on a missing
        # tail bar.
        if (
            use_cache
            and adjustment in ("all", "raw")
            and interval in self._INTRADAY_INTERVALS
        ):
            _key = (ticker, interval, adjustment)
            if self._bars.has(_key):
                _cov0, _cov1 = self._bars.coverage(_key)
                assert _cov0 is not None and _cov1 is not None  # has() above
                s0 = start_dt.tz_localize(None) if start_dt.tz is not None else start_dt
                s1 = end_dt.tz_localize(None) if end_dt.tz is not None else end_dt
                # Live-edge gate: serve when the newest bar the request can
                # consume — closed_bar_asof(s1), i.e. the engine's decision bar —
                # is banked (<= _cov1).  This exact form tolerates the feed's
                # sub-bucket skew (a bucket banks right at its close +
                # pipeline-delay).  The un-banked remainder past the slice is
                # clamped, mirroring the delayed feed's view.
                _needed = closed_bar_asof(s1, interval)
                _mode = self._mem_serve_mode(_cov1, _needed, interval)
                # Serve (banked, or a never-banks pre-open first-ask), wait for the
                # next real bar the stream is about to bank, else fall to REST below.
                if _mode == "serve" and s0 <= _cov1:
                    _head = self._mem_ensure_head(
                        ticker, interval, adjustment, s0, _cov0
                    )
                    if _head is not None and _head <= s1:
                        _out = self._bars.window(_key, _head, s1)
                        if _out is not None and not _out.empty:
                            self.logger.debug(
                                "MemBars hit %s (%s, %s): %d rows in [%s, %s]",
                                adjustment,
                                ticker,
                                interval,
                                len(_out),
                                _head,
                                s1,
                            )
                            return _out
                # Decision bar not banked YET.  If it is DUE — the very next
                # bucket past the stored tail (the ws settles it within moments
                # of the engine's boundary fire) — wait it out BEFORE racing
                # REST, waking on the worker's settle event (no blind polling);
                # a genuinely lagging/dead stream still falls through (warn).
                elif _mode == "wait":
                    _deadline = time.perf_counter() + self._MEM_EDGE_WAIT_S
                    _ev = (
                        self._bar_worker._settle
                        if self._bar_worker is not None
                        else None
                    )
                    while time.perf_counter() < _deadline:
                        _cov0, _cov1 = self._bars.coverage(_key)
                        if _cov0 is None or _cov1 is None:
                            break
                        if _needed <= _cov1 and s0 <= _cov1:
                            _head = self._mem_ensure_head(
                                ticker, interval, adjustment, s0, _cov0
                            )
                            if _head is not None and _head <= s1:
                                _out = self._bars.window(_key, _head, s1)
                                if _out is not None and not _out.empty:
                                    self.logger.debug(
                                        "MemBars hit (edge wait) %s (%s, %s): %d rows",
                                        adjustment,
                                        ticker,
                                        interval,
                                        len(_out),
                                    )
                                    return _out
                        if _ev is not None:
                            _ev.clear()
                            _ev.wait(self._MEM_EDGE_POLL_S)
                        else:
                            time.sleep(self._MEM_EDGE_POLL_S)
                self.logger.warning(
                    "MemBars miss %s (%s, %s): window [%s, %s] not covered by "
                    "in-memory store [%s, %s] — falling back to REST/cache",
                    adjustment,
                    ticker,
                    interval,
                    s0,
                    s1,
                    _cov0,
                    _cov1,
                )
            else:
                self.logger.warning(
                    "MemBars miss %s (%s, %s): store is empty (not seeded / "
                    "stream idle) — falling back to REST/cache",
                    adjustment,
                    ticker,
                    interval,
                )

        # Note: Cache key should include adjustment type to avoid mixing raw/adjusted
        cache_interval = interval
        if adjustment == "raw":
            cache_interval = f"{interval}_raw"

        if use_cache:
            # Check coverage first
            cov_min, cov_max = self._cache.get_coverage(ticker, cache_interval)

            req_start_utc, req_end_utc = parse_naive_utc(start_dt, end_dt)

            # Arrow coverage is segment-based.  A min/max envelope can hide an
            # interior provider failure, so repair every actual gap before the
            # legacy head/tail fast path considers this range complete.
            uncovered = self._cache.missing_ranges(
                ticker, start_dt, end_dt, cache_interval
            )
            interior_gap = (
                bool(uncovered)
                and cov_min is not None
                and cov_max is not None
                and cov_min <= req_start_utc
                and cov_max >= req_end_utc
            )
            if interior_gap:
                self.logger.warning(
                    "Repairing %d interior cache gap(s) for %s: %s to %s",
                    len(uncovered),
                    ticker,
                    start,
                    end,
                )
                for gap_start, gap_end in uncovered:
                    self._fetch_api_data(
                        ticker,
                        gap_start.isoformat(),
                        gap_end.isoformat(),
                        interval,
                        adjustment,
                        use_cache=True,
                        cache_interval=cache_interval,
                    )
                repaired = self._cache.get_superset(
                    ticker, start_dt, end_dt, cache_interval
                )
                if repaired is None:
                    raise HistoricalDataCoverageError(
                        f"Cache coverage remains incomplete for {ticker} "
                        f"[{start}, {end}] after gap repair"
                    )
                if repaired.empty:
                    return self._finalize_equity_index(repaired, interval)
                repaired = repaired.rename(columns=_BARS_RENAME)
                repaired["symbol"] = ticker
                return self._finalize_equity_index(repaired, interval)

            # If we have coverage
            if cov_min and cov_max:
                # Check if we need to extend
                needs_head = req_start_utc < cov_min
                # Bar-boundary floored tail: a request end that advanced by less
                # than one INTERVAL (no full new bar closed yet) is a cache hit,
                # not an uncovered tail — never race the provider for a bar that
                # cannot exist yet. This matches the MemBars fast path, which
                # already gates on ``closed_bar_asof``; the Arrow fallback was
                # request-envelope based and re-fetched the sub-INTERVAL tail on
                # every call (redundant API traffic, no coverage recorded).
                needs_tail = closed_bar_asof(req_end_utc, interval) > closed_bar_asof(
                    cov_max, interval
                )

                if not needs_head and not needs_tail:
                    # Fully covered: the cache read may still come back as a
                    # miss (every retry raced a concurrent supersede, or the
                    # day's partition is missing) — fetch and re-cache instead
                    # of serving empty as a covered cache hit.
                    df = self._cache.get(ticker, start_dt, end_dt, cache_interval)
                    if df is None:
                        df = self._fetch_api_data(
                            ticker,
                            start,
                            end,
                            interval,
                            adjustment,
                            use_cache=True,
                            cache_interval=cache_interval,
                        )
                    if df is None:
                        df = pd.DataFrame()
                    if not df.empty:
                        df = df.rename(columns=_BARS_RENAME)
                        df["symbol"] = ticker
                        self.logger.info(
                            "Cache hit for %s: %s to %s at %s interval, %d rows",
                            ticker,
                            start,
                            end,
                            interval,
                            len(df),
                        )
                    return self._finalize_equity_index(df, interval)

                # Partial coverage
                df_head = pd.DataFrame()
                df_tail = pd.DataFrame()

                if needs_head:
                    # Fetch head
                    # Note: Using cached fetching to update coverage safely
                    self.logger.info(
                        "Fetching missing head for %s: %s to %s", ticker, start, cov_min
                    )
                    df_head = self._fetch_api_data(
                        ticker,
                        start,
                        cov_min.isoformat(),
                        interval,
                        adjustment,
                        use_cache=True,
                        cache_interval=cache_interval,
                    )

                if needs_tail:
                    # Fetch tail
                    self.logger.info(
                        "Fetching missing tail for %s: %s to %s", ticker, cov_max, end
                    )
                    df_tail = self._fetch_api_data(
                        ticker,
                        cov_max.isoformat(),
                        end,
                        interval,
                        adjustment,
                        use_cache=True,
                        cache_interval=cache_interval,
                    )

                # Return combined from cache - since we just fetched/cached the missing parts
                df_mid = self._cache.get(ticker, start_dt, end_dt, cache_interval)

                # Prepare parts for robust merge
                parts = []

                # 1. Head (Memory)
                if not df_head.empty:
                    parts.append(df_head)

                # 2. Mid (Cache)
                if df_mid is not None and not df_mid.empty:
                    # Normalize columns to match API output (Title Case)
                    df_mid = df_mid.rename(columns=_BARS_RENAME)
                    df_mid["symbol"] = ticker
                    parts.append(df_mid)

                # 3. Tail (Memory)
                if not df_tail.empty:
                    parts.append(df_tail)

                # Merge and Deduplicate
                if parts:
                    # Combine all available sources
                    combined = pd.concat(parts)
                    combined = combined[~combined.index.duplicated(keep="last")]
                    combined = combined.sort_index()
                    combined["symbol"] = ticker
                    return self._finalize_equity_index(combined, interval)
                else:
                    # Fallthrough if get returns None/Empty but we fetched ???
                    # This might happen if fetch returned empty DF (no data for that period).
                    return pd.DataFrame()

        # No cache or no coverage -> Fetch all
        self.logger.info("Fetching all data for %s: %s to %s", ticker, start, end)
        df = self._fetch_api_data(
            ticker,
            start,
            end,
            interval,
            adjustment,
            use_cache=use_cache,
            cache_interval=cache_interval,
        )

        # Note: Cache is updated inside _fetch_api_data if use_cache is True
        return self._finalize_equity_index(df, interval)

    def get_data(
        self,
        instrument,
        kind: str,
        cadence: str,
        start,
        end,
        *,
        use_cache: bool = True,
    ) -> pd.DataFrame:
        """Fulfill one ``bars``/``raw_bars`` read for ``[start, end]``.

        Routes the read's symbol, cadence and kind into the existing live
        fetch/cache path so a read and the engine's ``get_historical_data`` path
        share one source of truth with the same canonical column shape. ``kind``
        names the adjustment space (``raw_bars`` reads unadjusted closes), which
        is a series rather than a flag on one read.
        """
        if kind not in self.kinds:
            raise ValueError(f"AlpacaDataHandler serves {self.kinds}, got {kind!r}")
        self._ensure_stream(instrument.symbol, cadence)
        frame = self.get_historical_data(
            ticker=instrument.symbol,
            start=start,
            end=end,
            interval=cadence,
            use_cache=use_cache,
            adjustment="raw" if kind == "raw_bars" else "all",
        )
        return validate_bars(frame) if frame is not None and not frame.empty else frame

    async def feed(
        self,
        instrument,
        kind: str,
        cadence: str,
        *,
        lookback: pd.Timedelta | None = None,
        since: pd.Timestamp | str | None = None,
    ) -> AsyncIterator[tuple[pd.DataFrame, pd.Timestamp]]:
        """Yield one ``(frame, stamp)`` decision item per settled ``cadence`` bar.

        Items arrive in ascending time order, one per bucket the live stream
        banks; ``stamp`` is the settled bar's open stamp — the event's decision
        instant, keyed on by the consumer's session gate and fill clock — and
        ``frame`` is the closed slice of ``[closed - lookback, closed]``, where
        ``closed`` is :func:`quant.utils.time.closed_bar_asof` of that stamp, so
        the frame's right edge trails the stamp by the closed-bar rule. The
        first frame seeds the trailing window from this handler's own history,
        so a consumer needs no separate warmup read. The rule is the one the
        replay feeds apply, so a live frame and a replayed frame of the same
        series are identical. ``since`` bounds the events; a frame carries
        ``lookback`` of history, or everything from ``since`` when no lookback
        is given. A frame may be empty; a consumer must not index into it.

        Waiting is the handler's job: the aggregator's single writer thread
        calls this feed's listener when a bucket is stored, and the listener
        hands the bar to this consumer's event loop. Nothing here sleeps, polls
        a clock, or re-reads the store to discover that a bar closed. The
        listener is removed when the consumer stops (``break``/``aclose``) or
        fails, so a closed feed leaves nothing behind.

        A ``kind`` this source cannot answer, or a cadence the live bar stream
        does not bucket, raises rather than waiting forever for a bar that can
        never arrive.
        """
        if kind not in self.kinds:
            raise ValueError(f"AlpacaDataHandler serves {self.kinds}, got {kind!r}")
        interval = self._normalize_interval(cadence)
        if interval not in self._STREAM_INTERVALS:
            raise ValueError(
                f"AlpacaDataHandler cannot feed {cadence!r} bars: the live bar "
                f"stream settles {sorted(self._STREAM_INTERVALS)}"
            )
        symbol = str(instrument.symbol).upper()
        self._ensure_stream(instrument.symbol, interval)
        loop = asyncio.get_running_loop()
        settled: asyncio.Queue[SettledBar] = asyncio.Queue()

        def _bridge(bar: SettledBar) -> None:
            # Runs on the aggregator's writer thread: hand the bar to the
            # consumer's loop instead of touching asyncio state from here.
            if bar.symbol.upper() == symbol and bar.interval == interval:
                loop.call_soon_threadsafe(settled.put_nowait, bar)

        self._bars.add_listener(_bridge)
        try:
            window: pd.DataFrame | None = None
            origin = pd.Timestamp(since) if since is not None else None
            while True:
                bar = await settled.get()
                if origin is not None and bar.timestamp < origin:
                    continue
                if origin is None:
                    origin = bar.timestamp
                closed = closed_bar_asof(bar.timestamp, interval)
                start = closed - lookback if lookback is not None else origin
                if window is None:
                    # Seed the trailing window once. The read runs one cadence
                    # past the event's closed bound so the bar that boundary
                    # names is in the buffer before a frame selects it.
                    seed_end = closed + pd.Timedelta(_interval_timedelta(interval))
                    window = self.get_data(instrument, kind, interval, start, seed_end)
                    if window is None:
                        window = pd.DataFrame()
                    elif not window.empty:
                        window = window.loc[window.index <= closed]
                yield closed_window(window, start, closed, interval), bar.timestamp
                window = _extend_window(window, bar)
                if lookback is not None:
                    # The next frame's bound is this bar's open stamp, so its
                    # lower edge is at worst this bar minus the lookback; older
                    # rows can never be selected again.
                    window = window.loc[window.index >= bar.timestamp - lookback]
        finally:
            self._bars.remove_listener(_bridge)

    def _interval_to_schema(self, interval: str) -> str:
        """Convert interval string to Databento schema."""
        if interval in ["1m", "1"]:
            return "ohlcv-1m"
        if interval in ["5m", "5"]:
            return "ohlcv-1m"
        if interval in ["15m", "15"]:
            return "ohlcv-1m"
        if interval in ["30m", "30"]:
            return "ohlcv-1m"
        if interval in ["1h", "60"]:
            return "ohlcv-1h"
        if interval in ["1d", "d"]:
            return "ohlcv-1d"
        # Declared intraday cadences (60m / 2h / 4h) are served at minute
        # granularity and resampled below. This is exactly the set the RTH
        # filter and UTC-naive normalizer gate on, so an admitted cadence
        # keeps the canonical frame shape; anything outside it (e.g. 3h / 10m)
        # is not a declared cadence and is rejected loudly.
        if interval in self._INTRADAY_INTERVALS:
            return "ohlcv-1m"
        # Never silently re-fetch an unknown cadence as 1-minute data; the
        # previous fallback served the wrong schema for e.g. weekly/monthly.
        raise ValueError(
            f"unsupported bar interval {interval!r}: Databento schema "
            "mapping covers minute / hour / day cadences only"
        )

    def _fetch_from_databento(
        self, ticker: str, start: str, end: str, interval: str
    ) -> pd.DataFrame:
        """Fetch historical data from Databento."""
        schema = self._interval_to_schema(interval)
        client = getattr(self, "databento_client", None)
        if client is None:
            # The provider was requested but init flipped to Alpaca (no
            # DATABENTO_API_KEY at handler build): dereferencing the unset
            # client would fail with a confusing AttributeError deep in the
            # SDK path — surface a clear, actionable error instead.
            raise HistoricalDataFetchError(
                f"databento provider selected for {ticker} but no databento "
                "client was initialized (DATABENTO_API_KEY missing at handler "
                "build; the handler fell back to Alpaca)"
            )

        try:
            # Suppress Databento warnings
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                data = client.timeseries.get_range(
                    dataset="XNAS.ITCH",
                    symbols=ticker,
                    schema=schema,
                    start=start,
                    end=end,
                    stype_in="raw_symbol",
                )

            df = data.to_df()

            if df.empty:
                return pd.DataFrame()

            # Rename columns to match Alpaca format
            column_mapping = {"ts_event": "timestamp", **_BARS_RENAME}
            df = df.rename(columns=column_mapping)

            if "timestamp" in df.columns:
                df = df.set_index("timestamp")
            df = df.sort_index()

            # Convert prices from int64 if needed (Databento often returns fixed point)
            for col in ["Open", "High", "Low", "Close"]:
                if col in df.columns and df[col].dtype == "int64":
                    df[col] = df[col] / 1e9

            # Ensure required columns exist
            required_cols = ["Open", "High", "Low", "Close", "Volume"]
            for col in required_cols:
                if col not in df.columns:
                    df[col] = 0.0

            # Resample if needed (e.g. 1m -> 5m)
            if schema == "ohlcv-1m" and interval not in ["1m", "1"]:
                rule = interval.replace("m", "T").replace("min", "T")
                if rule.isdigit():  # e.g. "5"
                    rule += "T"

                # Resample OHLCV
                agg_dict = {
                    "Open": "first",
                    "High": "max",
                    "Low": "min",
                    "Close": "last",
                    "Volume": "sum",
                }
                df = df.resample(rule).agg(agg_dict).dropna()

            return df

        except Exception as e:
            self.logger.error("Databento fetch error for %s: %s", ticker, e)
            # An exception is not an empty successful response.  In particular,
            # do not let _fetch_api_data mark this interval as cache-covered.
            raise HistoricalDataFetchError(
                f"Databento fetch failed for {ticker} [{start}, {end}]"
            ) from e

    def clear_cache(self, older_than_days=None):
        """
        Clear the cached data.

        Args:
            older_than_days: If provided, only clear cache files older than this many days
        """
        if older_than_days is not None:
            self._cache.cleanup_old_entries(days_old=older_than_days)
        else:
            self._cache.clear_cache()

    def get_option_expirations(
        self, ticker: str, exp_gte: str, exp_lte: str, limit: int = 10
    ) -> list[str]:
        """Return sorted unique expiration date strings (YYYY-MM-DD) for *ticker*
        within the given date range.  Uses the first available TradingClient so
        the result is broker-account-agnostic (reference data only).

        Returns an empty list when no expirations are found or on error.
        """
        client = next(iter(self.clients.values()), None)
        if client is None:
            self.logger.warning("get_option_expirations: no TradingClient available.")
            return []
        try:
            resp = client.get_option_contracts(
                GetOptionContractsRequest(
                    underlying_symbols=[ticker],
                    expiration_date_gte=exp_gte,
                    expiration_date_lte=exp_lte,
                    limit=limit,
                )
            )
            contracts = resp.option_contracts
            if contracts:
                return sorted(
                    {
                        c.expiration_date.strftime("%Y-%m-%d")
                        if hasattr(c.expiration_date, "strftime")
                        else str(c.expiration_date)
                        for c in contracts
                    }
                )
        except Exception as e:
            self.logger.warning("Alpaca expiration lookup failed for %s: %s", ticker, e)
        return []
