from __future__ import annotations

import logging

import numpy as np
import pandas as pd

logger = logging.getLogger(__name__)


def calculate_metrics(
    strategy_returns: pd.Series,
    benchmark_returns: pd.Series,
    positions: pd.Series | None = None,
    trades_df: pd.DataFrame | None = None,
) -> dict[str, float]:
    """Standardized backtest performance metrics via ``quantstats``.

    Returns the same public keys the backtester has always surfaced, but the
    underlying computations (CAGR, Sharpe, Sortino, max drawdown, volatility,
    alpha, beta) are delegated to ``quantstats`` — the small, widely-adopted
    performance/analytics package — so results are reproducible instead of a
    hand-rolled re-implementation. Inputs are treated as *daily* returns.
    """
    import quantstats as qs

    returns = pd.to_numeric(strategy_returns, errors="coerce").dropna().astype(float)
    bench = pd.to_numeric(benchmark_returns, errors="coerce").dropna().astype(float)

    def _num(value: object) -> float:
        try:
            v = float(value)  # type: ignore[arg-type]
            return v if np.isfinite(v) else 0.0
        except (TypeError, ValueError):
            return 0.0

    metrics: dict[str, float] = {}
    metrics["Total_Return"] = _num((1 + returns).prod() - 1) if len(returns) else 0.0
    metrics["Benchmark_Return"] = _num((1 + bench).prod() - 1) if len(bench) else 0.0
    if len(returns):
        cagr = _num(qs.stats.compounding(returns))  # type: ignore[unresolved-attribute]
        metrics["Annual_Return"] = cagr
        metrics["CAGR"] = cagr
        metrics["Volatility"] = _num(qs.stats.volatility(returns))
        metrics["Sharpe_Ratio"] = _num(qs.stats.sharpe(returns))
        metrics["Sortino_Ratio"] = _num(qs.stats.sortino(returns))
        metrics["Max_Drawdown"] = _num(qs.stats.max_drawdown(returns))
        metrics["Calmar_Ratio"] = _num(qs.stats.calmar(returns))
    else:
        metrics.update(
            {
                "Annual_Return": 0.0,
                "CAGR": 0.0,
                "Volatility": 0.0,
                "Sharpe_Ratio": 0.0,
                "Sortino_Ratio": 0.0,
                "Max_Drawdown": 0.0,
                "Calmar_Ratio": 0.0,
            }
        )

    # Alpha/beta need equal-length returns/benchmark; align and drop NaNs first.
    if len(returns) and len(bench) and len(returns) == len(bench):
        aligned = pd.concat([returns, bench], axis=1).dropna()
        aligned.columns = ["ret", "bench"]
        if len(aligned) > 2:
            metrics["Beta"] = _num(
                qs.stats.beta(aligned["ret"], aligned["bench"])  # type: ignore[unresolved-attribute]
            )
            metrics["Alpha"] = _num(
                qs.stats.alpha(  # type: ignore[unresolved-attribute]
                    aligned["ret"], aligned["bench"], rf=0.0
                )
            )
        else:
            metrics["Beta"] = 0.0
            metrics["Alpha"] = 0.0
    else:
        metrics["Beta"] = 0.0
        metrics["Alpha"] = 0.0

    # Exposure + win rate are lightweight activity stats (not provided by
    # quantstats). ``positions`` shares the returns index (the backtester
    # builds it that way).
    if positions is not None and len(positions):
        pos = positions.reindex(returns.index).fillna(0)
        metrics["Exposure"] = float((pos != 0).mean())
        active = returns[pos != 0]
        metrics["Win_Rate"] = float((active > 0).mean()) if len(active) else 0.0
    else:
        metrics["Exposure"] = 0.0
        metrics["Win_Rate"] = 0.0

    # A trade-based win rate supersedes the day-based estimate when PnL exists.
    if trades_df is not None and not trades_df.empty and "PnL" in trades_df.columns:
        pnls = pd.to_numeric(trades_df["PnL"], errors="coerce").dropna()
        if len(pnls):
            metrics["Win_Rate"] = float((pnls > 0).mean())

    return metrics


def apply_breach_exit_cbbo(
    breach_cbbo: dict,
    leg_meta: dict,
    S_exit: float,
    exit_time,
    leg_mids: dict,
    methods: dict,
    exit_bar_ts: dict,
    *,
    is_tp_exit: bool = False,
    tv_per_short: float = 0.0,
) -> tuple[dict[str, float], dict[str, float], list[str]]:
    """Price IC breach exit legs with per-leg CBBO (no all-or-nothing clear).

    Keeps valid CBBO mids/bid/ask on available legs; only missing legs fall
    back to intrinsic (or TP time-value floor on short legs). Ask-debit is
    enabled by the caller only when the returned bid/ask maps cover all four
    legs (``missed`` empty).

    Returns ``(exit_bids, exit_asks, missed_leg_keys)``.
    """
    exit_bids: dict[str, float] = {}
    exit_asks: dict[str, float] = {}
    missed: list[str] = []

    for ln in ("lp", "sp", "sc", "lc"):
        cb = breach_cbbo.get(ln)
        if cb is not None and float(cb.get("mid", -1)) >= 0:
            leg_mids[ln] = float(cb["mid"])
            exit_bids[ln] = float(cb["bid"])
            exit_asks[ln] = float(cb["ask"])
            methods[ln] = "breach_cbbo"
            exit_bar_ts[ln] = f"cbbo@{exit_time}"
            continue

        missed.append(ln)
        ot, k = leg_meta[ln]
        if ot == "put":
            iv = max(k - S_exit, 0.0)
        else:
            iv = max(S_exit - k, 0.0)
        if is_tp_exit and ln in ("sp", "sc"):
            iv = max(iv, tv_per_short)
        methods[ln] = "tp_tv_fallback" if is_tp_exit else "breach_intrinsic_fallback"
        leg_mids[ln] = iv
        exit_bar_ts[ln] = f"S_breach={S_exit:.2f}"

    return exit_bids, exit_asks, missed
