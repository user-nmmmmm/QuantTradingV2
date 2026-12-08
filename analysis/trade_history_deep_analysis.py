"""Deep-dive checks for trade history logs.

This script supplements analysis/trade_history_analysis.py with bootstrap CIs,
benchmark alpha/beta, cost stress, reconciliation, R-multiples, exposure,
excess returns, regime/stress tests, execution funnel, health and capacity.

Usage:
    python analysis/trade_history_deep_analysis.py \
        --main-dir <main_run> --rich-dir <rich_run> \
        --ohlcv-dir data/binance/1d \
        --out-dir reports/trade_history_analysis/deep_dive
"""

from __future__ import annotations

import argparse
import json
import math
import re
from datetime import date, datetime
from pathlib import Path
from statistics import NormalDist
from typing import Any

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd


from analysis.trade_history_analysis import (
    PERIODS_PER_YEAR,
    add_market_features,
    compute_account_metrics,
    compute_trade_metrics,
    load_benchmark,
    load_equity,
    load_fills,
    load_price_features,
    reconstruct_fifo,
    summarize_groups,
)

RNG = np.random.default_rng(20261202)
NORMAL = NormalDist()


# ---------------------------------------------------------------------------
# basic helpers
# ---------------------------------------------------------------------------


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, (pd.Timestamp, datetime, date)):
        return value.isoformat()
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating,)):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if value is None:
        return None
    try:
        if pd.isna(value) and not isinstance(value, (dict, list, tuple, str)):
            return None
    except (TypeError, ValueError):
        pass
    return value


def _records(frame: pd.DataFrame | None) -> list[dict[str, Any]]:
    if frame is None or frame.empty:
        return []
    out = frame.copy()
    for column in out.columns:
        if pd.api.types.is_datetime64_any_dtype(out[column]):
            out[column] = out[column].dt.strftime("%Y-%m-%d")
    return _json_safe(out.to_dict(orient="records"))


def _pct(value: Any, digits: int = 2) -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "N/A"
    return f"{float(value) * 100:,.{digits}f}%"


def _num(value: Any, digits: int = 2) -> str:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return "N/A"
    return f"{float(value):,.{digits}f}"


def _md(frame: pd.DataFrame) -> str:
    if frame is None or frame.empty:
        return "_ (no data)_"
    cols = [str(c) for c in frame.columns]
    lines = ["| " + " | ".join(cols) + " |", "|" + "|".join(["---"] * len(cols)) + "|"]
    for row in frame.itertuples(index=False, name=None):
        cells = []
        for value in row:
            if isinstance(value, (float, np.floating)):
                cells.append(f"{float(value):,.4f}".rstrip("0").rstrip(".") if math.isfinite(float(value)) else "N/A")
            elif isinstance(value, (int, np.integer)):
                cells.append(f"{int(value):,}")
            else:
                cells.append("N/A" if value is None or (isinstance(value, float) and pd.isna(value)) else str(value))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# data loading
# ---------------------------------------------------------------------------


def load_dataset(trades_path: Path, equity_path: Path, benchmark_path: Path | None) -> dict[str, Any]:
    fills, fill_diag = load_fills(trades_path)
    trades, fifo_diag = reconstruct_fifo(fills)
    equity_frame = load_equity(equity_path)
    account, account_series = compute_account_metrics(equity_frame)
    trade_metrics = compute_trade_metrics(trades)
    benchmark = load_benchmark(benchmark_path)
    return {
        "fills": fills,
        "fill_diag": fill_diag,
        "trades": trades,
        "fifo_diag": fifo_diag,
        "equity_frame": equity_frame,
        "account": account,
        "account_series": account_series,
        "trade_metrics": trade_metrics,
        "benchmark": benchmark,
    }


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


def bootstrap_trade_ci(trades: pd.DataFrame, *, n_boot: int = 10000) -> dict[str, Any]:
    data = trades.loc[~trades["is_dust"]]
    net = data["net_pnl"].to_numpy(dtype=float)
    returns = data["net_return"].replace([np.inf, -np.inf], np.nan).dropna().to_numpy(dtype=float)
    n = len(net)
    idx = RNG.integers(0, n, size=(n_boot, n))
    samples = net[idx]
    positive = np.where(samples > 0, samples, 0.0).sum(axis=1)
    negative = np.where(samples < 0, samples, 0.0).sum(axis=1)
    pf = np.where(negative < 0, positive / np.abs(negative), np.inf)
    win = (samples > 0).mean(axis=1)
    expectancy = samples.mean(axis=1)
    mean_return = returns[idx].mean(axis=1) if len(returns) else np.array([])
    metrics = {
        "win_rate": win,
        "profit_factor": pf[np.isfinite(pf)],
        "expectancy": expectancy,
        "mean_net_return": mean_return,
    }
    out: dict[str, Any] = {"n_trades": n, "n_boot": n_boot}
    for name, values in metrics.items():
        if len(values) == 0:
            continue
        out[name] = {
            "p05": float(np.quantile(values, 0.05)),
            "p50": float(np.quantile(values, 0.50)),
            "p95": float(np.quantile(values, 0.95)),
            "mean": float(np.mean(values)),
            "std": float(np.std(values, ddof=1)),
        }
    return out


def block_bootstrap_account(
    equity: pd.Series, *, block: int = 20, n_boot: int = 2000
) -> dict[str, Any]:
    returns = equity.pct_change().replace([np.inf, -np.inf], np.nan).dropna().to_numpy(dtype=float)
    n = len(returns)
    if n < block * 2:
        return {"available": False}
    n_blocks = int(math.ceil(n / block))
    starts = RNG.integers(0, n - block + 1, size=(n_boot, n_blocks))
    offsets = np.arange(block)
    paths = np.empty((n_boot, n))
    for i in range(n_boot):
        idx = (starts[i, :, None] + offsets[None, :]).ravel()[:n]
        paths[i] = np.cumprod(1.0 + returns[idx])
    # Drawdowns are measured from the starting equity 1.0, as the point estimate's curve starts there.
    with_start = np.concatenate([np.ones((n_boot, 1)), paths], axis=1)
    terminal = paths[:, -1] - 1.0
    cagr = (1.0 + terminal) ** (PERIODS_PER_YEAR / n) - 1.0
    sampled_mean = np.array([returns[(starts[i, :, None] + offsets[None, :]).ravel()[:n]].mean() for i in range(min(n_boot, 500))])
    sampled_std = np.array([returns[(starts[i, :, None] + offsets[None, :]).ravel()[:n]].std(ddof=1) for i in range(min(n_boot, 500))])
    sharpe_small = sampled_mean / sampled_std * math.sqrt(PERIODS_PER_YEAR)
    running_max = np.maximum.accumulate(with_start, axis=1)
    drawdowns = with_start / running_max - 1.0
    mdd = drawdowns.min(axis=1)
    calmar = np.where(mdd < 0, cagr / np.abs(mdd), np.nan)
    out = {
        "available": True,
        "n_boot": n_boot,
        "block": block,
        "terminal_return": {
            "p05": float(np.quantile(terminal, 0.05)),
            "p50": float(np.quantile(terminal, 0.50)),
            "p95": float(np.quantile(terminal, 0.95)),
        },
        "cagr": {
            "p05": float(np.quantile(cagr, 0.05)),
            "p50": float(np.quantile(cagr, 0.50)),
            "p95": float(np.quantile(cagr, 0.95)),
        },
        "max_drawdown": {
            "p05": float(np.quantile(mdd, 0.05)),
            "p50": float(np.quantile(mdd, 0.50)),
            "p95": float(np.quantile(mdd, 0.95)),
        },
        "calmar": {
            "p05": float(np.nanquantile(calmar, 0.05)),
            "p50": float(np.nanquantile(calmar, 0.50)),
            "p95": float(np.nanquantile(calmar, 0.95)),
        },
        "sharpe_approx": {
            "p05": float(np.quantile(sharpe_small, 0.05)),
            "p50": float(np.quantile(sharpe_small, 0.50)),
            "p95": float(np.quantile(sharpe_small, 0.95)),
            "samples": int(len(sharpe_small)),
        },
    }
    return out


def _skew_kurtosis(values: np.ndarray) -> tuple[float, float]:
    clean = np.asarray(values, dtype=float)
    std = clean.std(ddof=1)
    if std <= 0:
        return 0.0, 3.0
    z = (clean - clean.mean()) / std
    return float(np.mean(z**3)), float(np.mean(z**4))


def probabilistic_sharpe(returns: pd.Series) -> dict[str, Any]:
    clean = returns.replace([np.inf, -np.inf], np.nan).dropna().to_numpy(dtype=float)
    n = len(clean)
    if n < 20:
        return {"available": False}
    sr = float(clean.mean() / clean.std(ddof=1))
    skew, kurt = _skew_kurtosis(clean)
    denom = math.sqrt(max(1e-12, 1.0 - skew * sr + (kurt - 1.0) / 4.0 * sr * sr))
    psr = float(NORMAL.cdf(sr * math.sqrt(n - 1) / denom))
    return {
        "available": True,
        "daily_sharpe": sr,
        "annualized_sharpe": sr * math.sqrt(PERIODS_PER_YEAR),
        "skew": skew,
        "kurtosis": kurt,
        "samples": n,
        "psr": psr,
    }


def deflated_sharpe(returns: pd.Series, trial_sharpes: list[float]) -> dict[str, Any]:
    """Approximate deflated Sharpe using the variance of trial Sharpes."""
    psr = probabilistic_sharpe(returns)
    if not psr.get("available") or len(trial_sharpes) < 2:
        return {"available": False}
    sr_daily = psr["daily_sharpe"]
    daily_trials = np.array(trial_sharpes, dtype=float) / math.sqrt(PERIODS_PER_YEAR)
    var_sr = float(np.var(daily_trials, ddof=1))
    n_trials = len(daily_trials)
    gamma = 0.5772156649015329
    z1 = NORMAL.inv_cdf(1.0 - 1.0 / n_trials)
    z2 = NORMAL.inv_cdf(1.0 - 1.0 / (n_trials * math.e))
    sr0 = math.sqrt(max(var_sr, 0.0)) * ((1.0 - gamma) * z1 + gamma * z2)
    denom = math.sqrt(max(1e-12, 1.0 - psr["skew"] * sr_daily + (psr["kurtosis"] - 1.0) / 4.0 * sr_daily**2))
    dsr = float(NORMAL.cdf((sr_daily - sr0) * math.sqrt(psr["samples"] - 1) / denom))
    return {
        "available": True,
        "n_trials": n_trials,
        "sr0_daily": sr0,
        "deflated_sharpe_probability": dsr,
        "psr": psr["psr"],
    }


# ---------------------------------------------------------------------------
# statistical significance
# ---------------------------------------------------------------------------


def alpha_beta(equity: pd.Series, benchmark: pd.Series | None) -> dict[str, Any]:
    if benchmark is None or benchmark.empty:
        return {"available": False}
    bench = benchmark.reindex(equity.index).ffill().dropna()
    strat = equity.reindex(bench.index).pct_change()
    bench_ret = bench.pct_change()
    joined = pd.concat([strat, bench_ret], axis=1).dropna()
    joined.columns = ["strategy", "benchmark"]
    if len(joined) < 30:
        return {"available": False}
    y = joined["strategy"].to_numpy(dtype=float)
    x = joined["benchmark"].to_numpy(dtype=float)
    X = np.column_stack([np.ones(len(x)), x])
    coeff, *_ = np.linalg.lstsq(X, y, rcond=None)
    alpha_daily, beta = float(coeff[0]), float(coeff[1])
    fitted = X @ coeff
    resid = y - fitted
    n = len(y)
    sse = float((resid**2).sum())
    sst = float(((y - y.mean()) ** 2).sum())
    sigma2 = sse / max(n - 2, 1)
    cov = sigma2 * np.linalg.inv(X.T @ X)
    se_alpha = math.sqrt(max(cov[0, 0], 0.0))
    se_beta = math.sqrt(max(cov[1, 1], 0.0))
    t_alpha = alpha_daily / se_alpha if se_alpha else np.nan
    t_beta = beta / se_beta if se_beta else np.nan
    p_alpha = float(2 * (1.0 - NORMAL.cdf(abs(t_alpha)))) if se_alpha else np.nan
    excess = joined["strategy"] - joined["benchmark"]
    ir = float(excess.mean() / excess.std(ddof=1) * math.sqrt(PERIODS_PER_YEAR)) if excess.std(ddof=1) else np.nan
    te = float(excess.std(ddof=1) * math.sqrt(PERIODS_PER_YEAR))
    up = joined[joined["benchmark"] > 0]
    down = joined[joined["benchmark"] < 0]
    up_capture = float(up["strategy"].mean() / up["benchmark"].mean()) if len(up) and up["benchmark"].mean() else np.nan
    down_capture = float(down["strategy"].mean() / down["benchmark"].mean()) if len(down) and down["benchmark"].mean() else np.nan
    return {
        "available": True,
        "samples": n,
        "alpha_daily": alpha_daily,
        "alpha_annualized": alpha_daily * PERIODS_PER_YEAR,
        "alpha_t": float(t_alpha),
        "alpha_p": p_alpha,
        "beta": beta,
        "beta_t": float(t_beta),
        "r_squared": float(1.0 - sse / sst) if sst else np.nan,
        "correlation": float(joined["strategy"].corr(joined["benchmark"])),
        "information_ratio": ir,
        "tracking_error": te,
        "up_capture": up_capture,
        "down_capture": down_capture,
    }


# ---------------------------------------------------------------------------
# benchmark regression
# ---------------------------------------------------------------------------


def cost_stress(
    trades: pd.DataFrame, equity: pd.Series, multipliers: list[float]
) -> tuple[pd.DataFrame, float, float]:
    data = trades.loc[~trades["is_dust"]].copy()
    gross_reference = float(data["gross_pnl_reference"].sum())
    total_cost = float((data["commission"] + data["slippage"]).sum())
    breakeven = gross_reference / total_cost if total_cost else np.nan
    rows: list[dict[str, Any]] = []
    for multiplier in multipliers:
        extra = (multiplier - 1.0) * (data["commission"] + data["slippage"])
        net = data["net_pnl"] - extra
        pf = float(net[net > 0].sum() / abs(net[net < 0].sum())) if (net < 0).any() else np.inf
        extra_by_date = extra.groupby(data["exit_date"]).sum()
        extra_daily = extra_by_date.reindex(equity.index, fill_value=0.0).cumsum()
        adjusted = equity - extra_daily
        adjusted_frame = pd.DataFrame({"timestamp": adjusted.index, "equity": adjusted.values})
        account, _ = compute_account_metrics(adjusted_frame)
        rows.append(
            {
                "multiplier": multiplier,
                "net_pnl": float(net.sum()),
                "win_rate": float((net > 0).mean()),
                "profit_factor": pf,
                "total_return": account.get("total_return"),
                "sharpe": account.get("sharpe"),
                "max_drawdown": account.get("max_drawdown"),
            }
        )
    return pd.DataFrame(rows), breakeven, total_cost / gross_reference if gross_reference else np.nan


def funding_sensitivity(trades: pd.DataFrame, rates: list[float]) -> pd.DataFrame:
    data = trades.loc[~trades["is_dust"]].copy()
    exposure_days = float((data["entry_notional"] * data["holding_days"]).sum())
    net = float(data["net_pnl"].sum())
    rows: list[dict[str, Any]] = []
    for rate in rates:
        cost = data["entry_notional"] * data["holding_days"] * rate
        adjusted = data["net_pnl"] - cost
        pf = float(adjusted[adjusted > 0].sum() / abs(adjusted[adjusted < 0].sum())) if (adjusted < 0).any() else np.inf
        rows.append(
            {
                "daily_funding_rate": rate,
                "annualized_rate": rate * 365.25,
                "estimated_cost": float(cost.sum()),
                "cost_pct_net": float(cost.sum() / net) if net else np.nan,
                "adjusted_net_pnl": float(adjusted.sum()),
                "adjusted_profit_factor": pf,
                "exposure_days": exposure_days,
            }
        )
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# FIFO reconciliation
# ---------------------------------------------------------------------------


def parse_report_metrics(report_path: Path) -> dict[str, float]:
    text = report_path.read_text(encoding="utf-8", errors="replace")
    patterns = {
        "total_trades": r"Total Trades[^\n:]*:\s*([-+0-9.]+)",
        "win_rate": r"Win Rate[^\n:]*:\s*([-+0-9.]+)",
        "profit_factor": r"Profit Factor[^\n:]*:\s*([-+0-9.]+)",
        "net_pnl": r"Net PnL[^\n:]*:\s*([-+0-9.]+)",
        "gross_pnl": r"Gross PnL[^\n:]*:\s*([-+0-9.]+)",
        "total_commission": r"Total Commission[^\n:]*:\s*([-+0-9.]+)",
        "total_slippage": r"Total Slippage[^\n:]*:\s*([-+0-9.]+)",
        "max_drawdown": r"Max Drawdown %[^\n:]*:\s*([-+0-9.]+)",
        "sharpe": r"Sharpe Ratio[^\n:]*:\s*([-+0-9.]+)",
    }
    out: dict[str, float] = {}
    for key, pattern in patterns.items():
        match = re.search(pattern, text)
        if match:
            out[key] = float(match.group(1))
    return out


def reconcile_main(
    trades: pd.DataFrame, trade_metrics: dict[str, Any], account: dict[str, Any], report_path: Path
) -> pd.DataFrame:
    report = parse_report_metrics(report_path)
    raw = compute_trade_metrics(trades, include_dust=True)
    rows = [
        ("trades", report.get("total_trades"), raw.get("trades"), report.get("total_trades", 0) - raw.get("trades", 0)),
        ("win_rate", report.get("win_rate"), raw.get("win_rate"), report.get("win_rate", 0) - raw.get("win_rate", 0)),
        (
            "profit_factor",
            report.get("profit_factor"),
            raw.get("profit_factor"),
            report.get("profit_factor", 0) - raw.get("profit_factor", 0),
        ),
        ("net_pnl", report.get("net_pnl"), raw.get("net_pnl"), report.get("net_pnl", 0) - raw.get("net_pnl", 0)),
        (
            "gross_pnl_fill",
            report.get("gross_pnl"),
            raw.get("gross_pnl_fill"),
            report.get("gross_pnl", 0) - raw.get("gross_pnl_fill", 0),
        ),
        (
            "total_commission",
            report.get("total_commission"),
            raw.get("total_commission"),
            report.get("total_commission", 0) - raw.get("total_commission", 0),
        ),
        (
            "total_slippage",
            report.get("total_slippage"),
            raw.get("total_slippage"),
            report.get("total_slippage", 0) - raw.get("total_slippage", 0),
        ),
        (
            "max_drawdown",
            report.get("max_drawdown"),
            account.get("max_drawdown"),
            report.get("max_drawdown", 0) - account.get("max_drawdown", 0),
        ),
        ("sharpe", report.get("sharpe"), account.get("sharpe"), report.get("sharpe", 0) - account.get("sharpe", 0)),
    ]
    return pd.DataFrame(rows, columns=["metric", "report", "reconstructed", "diff"])


def reconcile_rich(
    trades: pd.DataFrame, trade_metrics: dict[str, Any], fifo_diag: dict[str, Any], rich_dir: Path
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    metrics = json.loads((rich_dir / "metrics.json").read_text(encoding="utf-8"))
    close_events = pd.read_csv(rich_dir / "close_events.csv")
    closed_trades = pd.read_csv(rich_dir / "closed_trades.csv")
    rows = [
        ("fifo_trades", metrics.get("TotalTrades"), len(trades), len(trades) - metrics.get("TotalTrades", 0)),
        ("close_events", len(close_events), len(trades), len(trades) - len(close_events)),
        ("net_pnl", metrics.get("NetPnL"), trade_metrics.get("net_pnl"), trade_metrics.get("net_pnl", 0) - metrics.get("NetPnL", 0)),
        (
            "total_commission",
            metrics.get("TotalCommission"),
            trade_metrics.get("total_commission"),
            trade_metrics.get("total_commission", 0) - metrics.get("TotalCommission", 0),
        ),
        (
            "total_slippage",
            metrics.get("TotalSlippage"),
            trade_metrics.get("total_slippage"),
            trade_metrics.get("total_slippage", 0) - metrics.get("TotalSlippage", 0),
        ),
        (
            "gross_pnl_fill",
            metrics.get("GrossPnL"),
            trade_metrics.get("gross_pnl_fill"),
            trade_metrics.get("gross_pnl_fill", 0) - metrics.get("GrossPnL", 0),
        ),
    ]
    recon = pd.DataFrame(rows, columns=["metric", "metrics.json", "reconstructed", "diff"])

    # match close events
    our = trades.loc[~trades["is_dust"]].copy()
    our["symbol_n"] = our["symbol"].str.replace("/", "-", regex=False)
    our["exit_date"] = pd.to_datetime(our["exit_time"]).dt.normalize()
    events = close_events.copy()
    events["symbol_n"] = events["symbol"].str.replace("/", "-", regex=False)
    events["exit_date"] = pd.to_datetime(events["timestamp"]).dt.normalize()
    used: set[int] = set()
    matches = 0
    pnl_diffs: list[float] = []
    qty_diffs: list[float] = []
    price_diffs: list[float] = []
    for event in events.itertuples(index=False):
        candidates = our[
            (our["symbol_n"] == event.symbol_n)
            & (our["exit_date"] == event.exit_date)
            & (~our.index.isin(used))
        ]
        if candidates.empty:
            continue
        scores = (
            (candidates["qty"] - event.qty).abs() / max(abs(event.qty), 1e-12)
            + (candidates["exit_price"] - event.exit_price).abs() / max(abs(event.exit_price), 1e-12)
        )
        best_index = scores.idxmin()
        best_score = float(scores.loc[best_index])
        if best_score > 1e-4:
            continue
        used.add(best_index)
        matches += 1
        row = our.loc[best_index]
        pnl_diffs.append(float(row["net_pnl"] - event.realized_pnl))
        qty_diffs.append(float(row["qty"] - event.qty))
        price_diffs.append(float(row["exit_price"] - event.exit_price))
    event_match = pd.DataFrame(
        [
            ("close_events", len(events)),
            ("matched", matches),
            ("match_rate", matches / len(events) if len(events) else np.nan),
            ("max_qty_diff", float(np.max(np.abs(qty_diffs))) if qty_diffs else np.nan),
            ("max_price_diff", float(np.max(np.abs(price_diffs))) if price_diffs else np.nan),
            ("max_pnl_diff", float(np.max(np.abs(pnl_diffs))) if pnl_diffs else np.nan),
        ],
        columns=["check", "value"],
    )

    # position-level reconciliation vs closed_trades
    grouped = (
        close_events.groupby("position_id")
        .agg(realized_pnl=("realized_pnl", "sum"), close_events=("close_event_id", "size"), qty=("qty", "sum"))
        .reset_index()
    )
    merged = closed_trades.merge(grouped, on="position_id", how="left")
    position = pd.DataFrame(
        [
            ("closed_trades_rows", len(closed_trades)),
            ("close_events_rows", len(close_events)),
            ("positions", len(grouped)),
            ("positions_with_multiple_close_events", int((grouped["close_events"] > 1).sum())),
            ("position_pnl_correlation", float(merged["net_pnl"].corr(merged["realized_pnl"]))),
            ("position_pnl_max_diff", float((merged["net_pnl"] - merged["realized_pnl"]).abs().max())),
        ],
        columns=["check", "value"],
    )
    return recon, event_match, position


# ---------------------------------------------------------------------------
# R-multiple / MAE / MFE
# ---------------------------------------------------------------------------


def r_multiple_analysis(rich_dir: Path) -> tuple[dict[str, Any], pd.DataFrame, pd.DataFrame]:
    closed = pd.read_csv(rich_dir / "closed_trades.csv")
    events = pd.read_csv(rich_dir / "close_events.csv")
    qty = events.groupby("position_id").agg(qty=("qty", "sum"), close_events=("close_event_id", "size")).reset_index()
    data = closed.merge(qty, on="position_id", how="left")
    data["holding_days"] = (
        pd.to_datetime(data["exit_time"]) - pd.to_datetime(data["entry_time"])
    ).dt.total_seconds() / 86400.0
    data["r_net"] = data["net_pnl"] / data["initial_risk"]
    data["mae_pnl"] = data["mae"] * data["qty"]
    data["mfe_pnl"] = data["mfe"] * data["qty"]
    data["mae_r"] = data["mae_pnl"] / data["initial_risk"]
    data["mfe_r"] = data["mfe_pnl"] / data["initial_risk"]
    data["capture_ratio"] = np.where(data["mfe_pnl"] > 0, data["net_pnl"] / data["mfe_pnl"], np.nan)
    data = data.replace([np.inf, -np.inf], np.nan)
    r = data["r_net"].dropna()
    summary = {
        "trades": int(len(data)),
        "r_mean": float(r.mean()),
        "r_median": float(r.median()),
        "r_std": float(r.std(ddof=1)),
        "r_p05": float(r.quantile(0.05)),
        "r_p95": float(r.quantile(0.95)),
        "r_win_rate": float((r > 0).mean()),
        "r_expectancy": float(r.mean()),
        "r_profit_factor": float(r[r > 0].sum() / abs(r[r < 0].sum())) if (r < 0).any() else np.inf,
        "r_sqn": float(math.sqrt(len(r)) * r.mean() / r.std(ddof=1)) if r.std(ddof=1) else np.nan,
        "mae_r_mean": float(data["mae_r"].mean()),
        "mae_r_median": float(data["mae_r"].median()),
        "mfe_r_mean": float(data["mfe_r"].mean()),
        "mfe_r_median": float(data["mfe_r"].median()),
        "mae_over_1r_pct": float((data["mae_r"] > 1.0).mean()),
        "capture_ratio_median": float(data["capture_ratio"].median()),
        "avg_holding_days": float(data["holding_days"].mean()),
    }

    def by_exit(group: pd.DataFrame) -> pd.Series:
        net = group["net_pnl"]
        return pd.Series(
            {
                "trades": len(group),
                "win_rate": float((net > 0).mean()),
                "net_pnl": float(net.sum()),
                "avg_r": float(group["r_net"].mean()),
                "median_r": float(group["r_net"].median()),
                "profit_factor": float(net[net > 0].sum() / abs(net[net < 0].sum())) if (net < 0).any() else np.inf,
                "avg_hold_days": float(group["holding_days"].mean()),
                "avg_mae_r": float(group["mae_r"].mean()),
                "avg_mfe_r": float(group["mfe_r"].mean()),
                "capture_ratio_median": float(group["capture_ratio"].median()),
            }
        )

    exit_table = data.groupby("exit_reason").apply(by_exit, include_groups=False).reset_index()
    exit_table = exit_table.sort_values("net_pnl", ascending=False).reset_index(drop=True)
    return summary, data, exit_table


# ---------------------------------------------------------------------------
# R-multiple, MAE and MFE
# ---------------------------------------------------------------------------


def _concurrent_positions(trades: pd.DataFrame, index: pd.DatetimeIndex) -> tuple[pd.Series, pd.Series]:
    """Distinct symbols held on each day, and the entry notional held.

    FIFO splits one position into a row per (entry lot, closing fill); counting rows would count
    one position several times, so the count is the number of distinct (symbol, direction) pairs. Notional stays a
    sum because each row carries only its own matched quantity.
    """
    held: dict[pd.Timestamp, set[tuple[str, str]]] = {day: set() for day in index}
    notional = pd.Series(0.0, index=index)
    for trade in trades.loc[~trades["is_dust"]].itertuples(index=False):
        days = pd.date_range(trade.entry_date, trade.exit_date, freq="D").intersection(index)
        if len(days):
            for day in days:
                held[day].add((str(trade.symbol), str(getattr(trade, "direction", ""))))
            notional.loc[days] += float(trade.entry_notional)
    count = pd.Series([len(held[day]) for day in index], index=index, dtype=int)
    return count, notional


def exposure_analysis(
    equity_frame: pd.DataFrame,
    trades: pd.DataFrame,
    benchmark: pd.Series | None,
) -> tuple[dict[str, Any], pd.DataFrame]:
    equity = equity_frame.set_index("timestamp")["equity"].dropna()
    count, notional = _concurrent_positions(trades, equity.index)
    exposure_ratio = (notional / equity.reindex(notional.index)).replace([np.inf, -np.inf], np.nan)
    if "cash" in equity_frame.columns:
        cash = equity_frame.set_index("timestamp")["cash"].reindex(equity.index).ffill()
        invested = (1.0 - cash / equity).clip(lower=0, upper=5)
    elif "gross_exposure_pct_equity" in equity_frame.columns:
        invested = equity_frame.set_index("timestamp")["gross_exposure_pct_equity"].reindex(equity.index).ffill() / 100.0
    else:
        invested = exposure_ratio

    cash_drag = None

    summary = {
        "days": int(len(equity)),
        "time_in_market_ratio": float((invested > 0.001).mean()),
        "avg_invested_ratio": float(invested.mean()),
        "median_invested_ratio": float(invested.median()),
        "max_invested_ratio": float(invested.max()),
        "avg_concurrent_positions": float(count.mean()),
        "max_concurrent_positions": int(count.max()),
        "avg_exposure_ratio": float(exposure_ratio.mean()),
        "p95_exposure_ratio": float(exposure_ratio.quantile(0.95)),
        "max_exposure_ratio": float(exposure_ratio.max()),
        "cash_drag_cumulative": cash_drag,
    }
    series = pd.DataFrame(
        {
            "invested_ratio": invested,
            "concurrent_positions": count,
            "gross_notional": notional,
            "exposure_ratio": exposure_ratio,
        }
    )
    return summary, series


def risk_contribution(trades: pd.DataFrame, equity_index: pd.DatetimeIndex) -> tuple[pd.DataFrame, pd.DataFrame, float]:
    data = trades.loc[~trades["is_dust"]].copy()
    daily = (
        data.pivot_table(index="exit_date", columns="symbol", values="net_pnl", aggfunc="sum")
        .reindex(equity_index, fill_value=0.0)
        .fillna(0.0)
    )
    total = daily.sum(axis=1)
    variance = float(total.var(ddof=1))
    covariance = daily.cov()
    rows = []
    for symbol in daily.columns:
        cov = float(covariance.loc[symbol].sum())
        rows.append(
            {
                "symbol": symbol,
                "trades": int((data["symbol"] == symbol).sum()),
                "net_pnl": float(data.loc[data["symbol"] == symbol, "net_pnl"].sum()),
                "daily_pnl_std": float(daily[symbol].std(ddof=1)),
                "risk_contribution": cov / variance if variance else np.nan,
                "volatility_share": float(daily[symbol].std(ddof=1) / total.std(ddof=1)) if total.std(ddof=1) else np.nan,
            }
        )
    table = pd.DataFrame(rows).sort_values("risk_contribution", ascending=False).reset_index(drop=True)
    corr = daily.corr()
    eig = np.linalg.eigvalsh(corr.fillna(0.0).to_numpy())
    eig = np.clip(eig, 0, None)
    effective_bets = float((eig.sum() ** 2) / (eig**2).sum()) if (eig**2).sum() else np.nan
    return table, corr, effective_bets


# ---------------------------------------------------------------------------
# funding, execution, health and capacity
# ---------------------------------------------------------------------------


def _asof_close(frame: pd.DataFrame, date: pd.Timestamp) -> float | None:
    subset = frame.loc[frame.index <= date, "close"]
    if subset.empty:
        return None
    return float(subset.iloc[-1])


def excess_return_analysis(
    trades: pd.DataFrame, ohlcv_dir: Path, benchmark: pd.Series | None
) -> tuple[dict[str, Any], pd.DataFrame]:
    features, _ = load_price_features(ohlcv_dir, None)
    rows: list[dict[str, Any]] = []
    for trade in trades.loc[~trades["is_dust"]].itertuples(index=False):
        frame = features.get(trade.symbol)
        if frame is None or frame.empty:
            continue
        entry_close = _asof_close(frame, trade.entry_date)
        exit_close = _asof_close(frame, trade.exit_date)
        if entry_close is None or exit_close is None or entry_close <= 0:
            continue
        direction = 1.0 if trade.direction == "long" else -1.0
        asset_return = exit_close / entry_close - 1.0
        excess = float(trade.net_return) - direction * asset_return

        btc_return = np.nan
        if benchmark is not None and not benchmark.empty:
            entry_btc = _asof_close(benchmark.to_frame("close"), trade.entry_date)
            exit_btc = _asof_close(benchmark.to_frame("close"), trade.exit_date)
            if entry_btc and exit_btc and entry_btc > 0:
                btc_return = direction * (exit_btc / entry_btc - 1.0)
        rows.append(
            {
                "trade_id": trade.trade_id,
                "symbol": trade.symbol,
                "direction": trade.direction,
                "entry_strategy": trade.entry_strategy,
                "entry_date": trade.entry_date,
                "exit_date": trade.exit_date,
                "net_return": float(trade.net_return),
                "asset_return": asset_return,
                "directional_asset_return": direction * asset_return,
                "excess_vs_asset": excess,
                "excess_vs_btc": float(trade.net_return) - btc_return if np.isfinite(btc_return) else np.nan,
            }
        )
    detail = pd.DataFrame(rows)
    if detail.empty:
        return {"available": False}, detail

    def summarize(group: pd.DataFrame) -> pd.Series:
        values = group["excess_vs_asset"].dropna()
        return pd.Series(
            {
                "trades": len(group),
                "avg_excess": float(values.mean()),
                "median_excess": float(values.median()),
                "excess_win_rate": float((values > 0).mean()) if len(values) else np.nan,
                "t_stat": float(values.mean() / values.std(ddof=1) * math.sqrt(len(values)))
                if len(values) > 1 and values.std(ddof=1) > 0
                else np.nan,
                "avg_excess_vs_btc": float(group["excess_vs_btc"].mean()),
            }
        )

    by_strategy = detail.groupby("entry_strategy").apply(summarize, include_groups=False).reset_index()
    by_strategy = by_strategy.sort_values("avg_excess", ascending=False).reset_index(drop=True)
    values = detail["excess_vs_asset"].dropna()
    summary = {
        "available": True,
        "trades_covered": int(len(detail)),
        "coverage_ratio": float(len(detail) / len(trades.loc[~trades["is_dust"]])),
        "avg_excess": float(values.mean()),
        "median_excess": float(values.median()),
        "excess_win_rate": float((values > 0).mean()),
        "t_stat": float(values.mean() / values.std(ddof=1) * math.sqrt(len(values)))
        if len(values) > 1 and values.std(ddof=1) > 0
        else np.nan,
        "avg_excess_vs_btc": float(detail["excess_vs_btc"].mean()),
    }
    return summary, by_strategy


# ---------------------------------------------------------------------------
# stress test and regime
# ---------------------------------------------------------------------------


def stress_test(equity: pd.Series, benchmark: pd.Series | None) -> pd.DataFrame:
    if benchmark is None or benchmark.empty:
        return pd.DataFrame()
    bench = benchmark.reindex(equity.index).ffill()
    windows = [
        ("2018 bear", "2018-01-01", "2018-12-31"),
        ("2020 COVID", "2020-02-19", "2020-03-23"),
        ("2020-2021 bull", "2020-04-01", "2021-11-10"),
        ("2022 bear", "2022-01-01", "2022-12-31"),
        ("2023 range", "2023-01-01", "2023-12-31"),
        ("2024-2026", "2024-01-01", "2026-07-31"),
    ]
    rows = []
    for label, start, end in windows:
        strat = equity.loc[start:end]
        b = bench.loc[start:end]
        if len(strat) < 5 or len(b) < 5:
            continue
        strat_return = strat.iloc[-1] / strat.iloc[0] - 1.0
        bench_return = b.iloc[-1] / b.iloc[0] - 1.0
        dd = (strat / strat.cummax() - 1.0).min()
        rows.append(
            {
                "window": label,
                "start": strat.index[0].date(),
                "end": strat.index[-1].date(),
                "strategy_return": float(strat_return),
                "strategy_mdd": float(dd),
                "benchmark_return": float(bench_return),
                "excess_return": float(strat_return - bench_return),
                "days": len(strat),
            }
        )
    return pd.DataFrame(rows)


def regime_analysis(
    equity: pd.Series, benchmark: pd.Series | None, trades: pd.DataFrame, ohlcv_dir: Path, benchmark_path: Path | None
) -> tuple[pd.DataFrame, pd.DataFrame]:
    if benchmark is None or benchmark.empty:
        return pd.DataFrame(), pd.DataFrame()
    bench = benchmark.reindex(equity.index).ffill()
    ma60 = bench.rolling(60, min_periods=30).mean()
    vol20 = bench.pct_change().rolling(20, min_periods=10).std(ddof=1) * math.sqrt(PERIODS_PER_YEAR)
    ret = equity.pct_change()
    frame = pd.DataFrame(
        {
            "ret": ret,
            "trend": np.where(bench > ma60, "bull", "bear"),
            "vol": np.where(vol20 > vol20.median(), "high_vol", "low_vol"),
            "bench_ret": bench.pct_change(),
        }
    ).dropna()
    def geo_ann(values: pd.Series) -> float:
        clean = values.replace([np.inf, -np.inf], np.nan).dropna()
        if clean.empty or (1.0 + clean).min() <= 0:
            return np.nan
        return float(np.expm1(np.log1p(clean).mean() * PERIODS_PER_YEAR))

    rows = []
    for keys, group in frame.groupby(["trend", "vol"]):
        values = group["ret"]
        active = values[values.abs() > 1e-12]
        rows.append(
            {
                "trend": keys[0],
                "vol": keys[1],
                "days": len(group),
                "strategy_ann_return_geo": geo_ann(values),
                "strategy_sharpe": float(values.mean() / values.std(ddof=1) * math.sqrt(PERIODS_PER_YEAR))
                if values.std(ddof=1)
                else np.nan,
                "strategy_positive_day_ratio": float((values > 0).mean()),
                "strategy_active_day_ratio": float((values.abs() > 1e-12).mean()),
                "strategy_active_hit_rate": float((active > 0).mean()) if len(active) else np.nan,
                "benchmark_ann_return_geo": geo_ann(group["bench_ret"]),
            }
        )
    regime_table = pd.DataFrame(rows)

    feature_trades, _ = add_market_features(trades, ohlcv_dir, benchmark_path)
    if "bench_ma_60d_dist" in feature_trades.columns:
        feature_trades["bench_regime"] = np.where(feature_trades["bench_ma_60d_dist"] > 0, "bull", "bear")
        trade_regime = summarize_groups(feature_trades, "bench_regime")
    else:
        trade_regime = pd.DataFrame()
    return regime_table, trade_regime


# ---------------------------------------------------------------------------
# execution funnel, health and capacity


def execution_analysis(rich_dir: Path) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, dict[str, Any]]:
    audit = pd.read_csv(rich_dir / "execution_audit.csv")
    stops = pd.read_csv(rich_dir / "stop_order_audit.csv")
    allocation = pd.read_csv(rich_dir / "allocation_audit.csv")
    risk = pd.read_csv(rich_dir / "risk_budget_reconciliation.csv")

    outcome = (
        audit.groupby(["outcome", "reason"])
        .agg(count=("order_id", "size"), fill_qty=("fill_qty", "sum"), avg_participation=("participation_rate", "mean"), avg_slippage=("total_slippage_rate", "mean"))
        .reset_index()
    )
    stop_rows = []
    for action, group in stops.groupby("action"):
        stop_rows.append(
            {
                "action": action,
                "count": len(group),
                "reasons": ", ".join(sorted(group["reason"].dropna().unique().tolist())),
            }
        )
    stop_table = pd.DataFrame(stop_rows)
    fill_stops = stops.loc[stops["action"] == "fill"].copy()
    if not fill_stops.empty:
        fill_stops["slip_bps"] = (fill_stops["fill_price"] - fill_stops["trigger_price"]).abs() / fill_stops["trigger_price"] * 1e4
        stop_slip = {
            "fills": int(len(fill_stops)),
            "mean_slip_bps": float(fill_stops["slip_bps"].mean()),
            "median_slip_bps": float(fill_stops["slip_bps"].median()),
            "p95_slip_bps": float(fill_stops["slip_bps"].quantile(0.95)),
        }
    else:
        stop_slip = {}

    accepted = allocation.loc[allocation["accepted"] == True].copy()  # noqa: E712
    rejected = allocation.loc[allocation["accepted"] == False].copy()  # noqa: E712
    allocation_table = pd.DataFrame(
        [
            ("decisions", len(allocation)),
            ("accepted", len(accepted)),
            ("rejected", len(rejected)),
            ("acceptance_rate", len(accepted) / len(allocation) if len(allocation) else np.nan),
            ("accepted_mean_score", accepted["score"].mean()),
            ("rejected_mean_score", rejected["score"].mean()),
            ("accepted_mean_rank", accepted["rank"].mean()),
            ("rejected_mean_rank", rejected["rank"].mean()),
            ("accepted_scaled", int((accepted["risk_budget_scale"] < 0.999).sum())),
        ],
        columns=["check", "value"],
    )
    risk_summary = {
        "rows": int(len(risk)),
        "breached": int(risk["breached"].sum()) if "breached" in risk.columns else None,
        "risk_ratio_mean": float(risk["risk_ratio"].mean()) if "risk_ratio" in risk.columns else None,
        "risk_ratio_max": float(risk["risk_ratio"].max()) if "risk_ratio" in risk.columns else None,
        "resize_actions": int((risk["action"] != "none").sum()) if "action" in risk.columns else None,
    }
    return outcome, stop_table, allocation_table, {"stop_slippage": stop_slip, "risk": risk_summary}


def health_analysis(rich_dir: Path, equity: pd.Series) -> tuple[pd.DataFrame, dict[str, Any]]:
    transitions = pd.read_csv(rich_dir / "strategy_health_transitions.csv")
    lifecycle = json.loads((rich_dir / "lifecycle.json").read_text(encoding="utf-8"))
    transitions["at"] = pd.to_datetime(transitions["at"], utc=True).dt.tz_localize(None)
    transitions = transitions.sort_values("at").reset_index(drop=True)
    end = equity.index[-1]
    rows = []
    for i, row in transitions.iterrows():
        start = row["at"]
        stop = transitions.loc[i + 1, "at"] if i + 1 < len(transitions) else end
        rows.append({"state": row["to"], "start": start, "end": stop, "days": max((stop - start).days, 0)})
    durations = pd.DataFrame(rows)
    duration_table = durations.groupby("state")["days"].sum().reset_index().sort_values("days", ascending=False)
    duration_table["share"] = duration_table["days"] / duration_table["days"].sum()
    summary = {
        "transitions": int(len(transitions)),
        "health_gated_days": lifecycle.get("health_gated_days"),
        "health_resume_count": lifecycle.get("health_resume_count"),
        "disabled_or_cooldown_at": lifecycle.get("disabled_or_cooldown_at"),
        "final_state": transitions.iloc[-1]["to"] if len(transitions) else "active",
        "duration_by_state": _records(duration_table),
    }
    return transitions, summary


def _load_adv20(ohlcv_dir: Path) -> dict[str, pd.Series]:
    out: dict[str, pd.Series] = {}
    for path in sorted(ohlcv_dir.glob("*.csv")):
        symbol = path.stem.replace("_", "-").upper()
        raw = pd.read_csv(path, encoding="utf-8-sig")
        raw["timestamp"] = pd.to_datetime(raw["timestamp"])
        raw = raw.sort_values("timestamp").set_index("timestamp")
        adv = (pd.to_numeric(raw["close"], errors="coerce") * pd.to_numeric(raw["volume"], errors="coerce")).rolling(20, min_periods=10).mean()
        out[symbol] = adv.dropna()
    return out


def capacity_analysis(
    fills: pd.DataFrame, ohlcv_dir: Path, initial_capital: float, *, rich: bool = False
) -> tuple[dict[str, Any], pd.DataFrame]:
    data = fills.copy()
    if rich and "participation_rate" in data.columns:
        data["participation"] = pd.to_numeric(data["participation_rate"], errors="coerce")
    else:
        adv = _load_adv20(ohlcv_dir)
        values = []
        for row in data.itertuples(index=False):
            series = adv.get(row.symbol)
            if series is None or series.empty:
                values.append(np.nan)
                continue
            asof = series.loc[series.index <= row.fill_time]
            values.append(float(row.notional / asof.iloc[-1]) if len(asof) and asof.iloc[-1] > 0 else np.nan)
        data["participation"] = values
    valid = data.dropna(subset=["participation", "notional", "slip_bps"]).copy()
    if valid.empty:
        return {"available": False}, pd.DataFrame()
    participation = valid["participation"].clip(lower=0)
    summary = {
        "available": True,
        "fills": int(len(valid)),
        "median_participation": float(participation.median()),
        "mean_participation": float(participation.mean()),
        "p95_participation": float(participation.quantile(0.95)),
        "max_participation": float(participation.max()),
        "capacity_multiple_1pct": float(0.01 / participation.median()) if participation.median() > 0 else np.nan,
        "capacity_multiple_5pct": float(0.05 / participation.median()) if participation.median() > 0 else np.nan,
        "current_capital": initial_capital,
    }
    try:
        valid["bucket"] = pd.qcut(valid["participation"].rank(method="first"), 5, labels=["Q1", "Q2", "Q3", "Q4", "Q5"])
    except ValueError:
        return summary, pd.DataFrame()
    bucket = (
        valid.groupby("bucket", observed=True)
        .agg(
            fills=("notional", "size"),
            avg_participation=("participation", "mean"),
            avg_notional=("notional", "mean"),
            mean_slip_bps=("slip_bps", "mean"),
            median_slip_bps=("slip_bps", "median"),
        )
        .reset_index()
    )
    return summary, bucket


# ---------------------------------------------------------------------------
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------


def _save(fig: plt.Figure, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def _chart_significance(out_dir: Path, boot_trade: dict[str, Any], boot_account: dict[str, Any], charts: list[str]) -> None:
    fig, axes = plt.subplots(1, 4, figsize=(14, 3.6))
    specs = [
        ("Win rate", boot_trade["win_rate"], 0.5, "%", 100),
        ("Profit factor", boot_trade["profit_factor"], 1.0, "x", 1),
        ("Expectancy", boot_trade["expectancy"], 0.0, "$", 1),
        ("Terminal return", boot_account["terminal_return"], 0.0, "%", 100),
    ]
    for axis, (title, stats, reference, unit, scale) in zip(axes, specs):
        p05, p50, p95 = stats["p05"] * scale, stats["p50"] * scale, stats["p95"] * scale
        axis.errorbar([0], [p50], yerr=[[p50 - p05], [p95 - p50]], fmt="o", color="#1f77b4", capsize=6)
        axis.axhline(reference * scale, color="#d62728", linewidth=0.8, linestyle="--")
        axis.set_title(title)
        axis.set_xticks([])
        axis.set_ylabel(unit)
        axis.text(
            0.05,
            0.95,
            f"5%: {p05:,.2f}\n50%: {p50:,.2f}\n95%: {p95:,.2f}",
            transform=axis.transAxes,
            va="top",
            fontsize=7,
        )
    _save(fig, out_dir / "10_significance.png")
    charts.append("10_significance.png")


def _chart_alpha_beta(out_dir: Path, main_data: dict[str, Any], alpha: dict[str, Any], charts: list[str]) -> None:
    if alpha.get("available"):
        equity = main_data["account_series"]["equity"]
        bench = main_data["benchmark"].reindex(equity.index).ffill()
        joined = pd.concat([equity.pct_change(), bench.pct_change()], axis=1).dropna()
        joined.columns = ["strategy", "benchmark"]
        x = joined["benchmark"].to_numpy() * 100
        y = joined["strategy"].to_numpy() * 100
        fig, ax = plt.subplots(figsize=(6.6, 4.8))
        ax.scatter(x, y, s=5, alpha=0.25, color="#1f77b4")
        line_x = np.linspace(np.quantile(x, 0.005), np.quantile(x, 0.995), 50)
        ax.plot(
            line_x,
            (alpha["alpha_daily"] + alpha["beta"] * line_x / 100) * 100,
            color="#d62728",
            linewidth=1.5,
            label="OLS fit",
        )
        ax.set_xlim(np.quantile(x, 0.005), np.quantile(x, 0.995))
        ax.set_ylim(np.quantile(y, 0.005), np.quantile(y, 0.995))
        ax.set_xlabel("Benchmark daily return (%)")
        ax.set_ylabel("Strategy daily return (%)")
        ax.set_title("Strategy vs benchmark daily returns")
        ax.text(
            0.03,
            0.97,
            f"alpha(ann)={alpha['alpha_annualized']*100:.2f}% (t={alpha['alpha_t']:.2f})\n"
            f"beta={alpha['beta']:.3f}\nIR={alpha['information_ratio']:.2f}\nR2={alpha['r_squared']:.3f}",
            transform=ax.transAxes,
            va="top",
            fontsize=8,
        )
        ax.legend(loc="lower right")
        _save(fig, out_dir / "11_alpha_beta.png")
        charts.append("11_alpha_beta.png")


def _chart_cost_stress(out_dir: Path, stress: pd.DataFrame, breakeven: float, charts: list[str]) -> None:
    if not stress.empty:
        fig, axes = plt.subplots(1, 2, figsize=(11, 3.8))
        axes[0].plot(stress["multiplier"], stress["net_pnl"] / 1000, marker="o", color="#1f77b4")
        axes[0].axhline(0, color="#d62728", linewidth=0.8, linestyle="--")
        axes[0].axvline(breakeven, color="#d62728", linewidth=0.8, linestyle=":")
        axes[0].set_title(f"Net PnL vs cost multiplier (breakeven {breakeven:.2f}x)")
        axes[0].set_xlabel("Cost multiplier")
        axes[0].set_ylabel("Net PnL ($k)")
        axes[1].plot(stress["multiplier"], stress["profit_factor"], marker="o", color="#ff7f0e")
        axes[1].axhline(1.0, color="#d62728", linewidth=0.8, linestyle="--")
        axes[1].axvline(breakeven, color="#d62728", linewidth=0.8, linestyle=":")
        axes[1].set_title("Profit factor vs cost multiplier")
        axes[1].set_xlabel("Cost multiplier")
        axes[1].set_ylabel("Profit factor")
        _save(fig, out_dir / "12_cost_stress.png")
        charts.append("12_cost_stress.png")


def _chart_r_multiple(out_dir: Path, r_detail: pd.DataFrame, r_exit: pd.DataFrame, charts: list[str]) -> None:
    if not r_detail.empty:
        fig, axes = plt.subplots(2, 2, figsize=(12, 7))
        r = r_detail["r_net"].clip(-2, 6)
        axes[0, 0].hist(r.dropna(), bins=35, color="#1f77b4", alpha=0.8)
        axes[0, 0].axvline(0, color="black", linewidth=0.8)
        axes[0, 0].set_title("R-multiple distribution (clipped -2..6)")
        axes[0, 0].set_xlabel("R")
        axes[0, 0].set_ylabel("Trades")
        axes[0, 1].scatter(
            r_detail["mae_r"].clip(0, 1.2),
            r_detail["mfe_r"].clip(0, 8),
            c=np.where(r_detail["net_pnl"] > 0, "#2ca02c", "#d62728"),
            s=14,
            alpha=0.55,
        )
        axes[0, 1].set_title("MAE-R vs MFE-R")
        axes[0, 1].set_xlabel("MAE (R)")
        axes[0, 1].set_ylabel("MFE (R)")
        exit_sorted = r_exit.sort_values("avg_r")
        colors = ["#2ca02c" if value >= 0 else "#d62728" for value in exit_sorted["avg_r"]]
        axes[1, 0].barh(exit_sorted["exit_reason"], exit_sorted["avg_r"], color=colors, alpha=0.85)
        axes[1, 0].axvline(0, color="black", linewidth=0.7)
        axes[1, 0].set_title("Average R by exit reason")
        axes[1, 0].set_xlabel("Average R")
        exit_net = r_exit.sort_values("net_pnl")
        colors = ["#2ca02c" if value >= 0 else "#d62728" for value in exit_net["net_pnl"]]
        axes[1, 1].barh(exit_net["exit_reason"], exit_net["net_pnl"], color=colors, alpha=0.85)
        axes[1, 1].axvline(0, color="black", linewidth=0.7)
        axes[1, 1].set_title("Net PnL by exit reason")
        axes[1, 1].set_xlabel("Net PnL")
        _save(fig, out_dir / "13_r_multiple.png")
        charts.append("13_r_multiple.png")


def _chart_exposure_risk(
    out_dir: Path,
    exposure_series: pd.DataFrame,
    risk_table: pd.DataFrame,
    risk_corr: pd.DataFrame,
    charts: list[str],
) -> None:
    if not exposure_series.empty and not risk_table.empty:
        fig, axes = plt.subplots(2, 2, figsize=(13, 8))
        exposure_series["invested_ratio"].rolling(30, min_periods=1).mean().plot(
            ax=axes[0, 0], color="#1f77b4", linewidth=1.0
        )
        axes[0, 0].set_title("Invested ratio (30d rolling mean)")
        axes[0, 0].set_ylabel("Ratio")
        exposure_series["concurrent_positions"].rolling(30, min_periods=1).mean().plot(
            ax=axes[0, 1], color="#ff7f0e", linewidth=1.0
        )
        axes[0, 1].set_title("Concurrent positions (30d rolling mean)")
        axes[0, 1].set_ylabel("Positions")
        risk_plot = risk_table.sort_values("risk_contribution")
        axes[1, 0].barh(risk_plot["symbol"], risk_plot["risk_contribution"] * 100, color="#9467bd", alpha=0.85)
        axes[1, 0].set_title("Risk contribution by symbol (variance share, %)")
        axes[1, 0].set_xlabel("%")
        corr = risk_corr.copy()
        im = axes[1, 1].imshow(corr.values, cmap="RdYlGn", vmin=-1, vmax=1)
        axes[1, 1].set_xticks(range(len(corr.columns)), corr.columns, rotation=90, fontsize=7)
        axes[1, 1].set_yticks(range(len(corr.index)), corr.index, fontsize=7)
        axes[1, 1].set_title("Daily PnL correlation")
        fig.colorbar(im, ax=axes[1, 1], fraction=0.03, pad=0.02)
        _save(fig, out_dir / "14_exposure_risk.png")
        charts.append("14_exposure_risk.png")


def _chart_excess_stress(
    out_dir: Path,
    excess_by_strategy: pd.DataFrame,
    stress_table: pd.DataFrame,
    charts: list[str],
) -> None:
    if not excess_by_strategy.empty and not stress_table.empty:
        fig, axes = plt.subplots(1, 2, figsize=(12, 4.2))
        plot = excess_by_strategy.sort_values("avg_excess")
        colors = ["#2ca02c" if value >= 0 else "#d62728" for value in plot["avg_excess"]]
        axes[0].barh(plot["entry_strategy"], plot["avg_excess"] * 100, color=colors, alpha=0.85)
        axes[0].axvline(0, color="black", linewidth=0.7)
        axes[0].set_title("Average excess return vs symbol buy & hold")
        axes[0].set_xlabel("Excess return per trade (%)")
        stress_plot = stress_table.copy()
        x = np.arange(len(stress_plot))
        axes[1].bar(
            x - 0.2,
            stress_plot["strategy_return"] * 100,
            width=0.4,
            label="Strategy return",
            color="#1f77b4",
        )
        axes[1].bar(
            x + 0.2,
            stress_plot["strategy_mdd"] * 100,
            width=0.4,
            label="Strategy MDD",
            color="#d62728",
            alpha=0.75,
        )
        axes[1].set_xticks(x, stress_plot["window"], rotation=25, fontsize=7)
        axes[1].axhline(0, color="black", linewidth=0.6)
        axes[1].set_title("Stress windows")
        axes[1].set_ylabel("%")
        axes[1].legend()
        _save(fig, out_dir / "15_excess_stress.png")
        charts.append("15_excess_stress.png")


def _chart_execution_health(
    out_dir: Path,
    execution_outcome: pd.DataFrame,
    stop_table: pd.DataFrame,
    health_transitions: pd.DataFrame,
    rich_equity: pd.Series,
    charts: list[str],
) -> None:
    fig, axes = plt.subplots(1, 3, figsize=(14, 3.8))
    outcome_plot = execution_outcome.groupby("outcome")["count"].sum().sort_values(ascending=False)
    axes[0].bar(outcome_plot.index.astype(str), outcome_plot.values, color="#1f77b4", alpha=0.85)
    axes[0].set_title("Execution outcomes")
    axes[0].set_ylabel("Count")
    stop_plot = stop_table.set_index("action")["count"] if not stop_table.empty else pd.Series(dtype=float)
    axes[1].bar(stop_plot.index.astype(str), stop_plot.values, color="#ff7f0e", alpha=0.85)
    axes[1].set_title("Protective stop actions")
    axes[1].set_ylabel("Count")
    axes[2].plot(rich_equity.index, rich_equity.values, color="#1f77b4", linewidth=1.0)
    for at in health_transitions["at"]:
        axes[2].axvline(at, color="#d62728", linewidth=0.6, alpha=0.45)
    axes[2].set_title("Rich equity with health transitions")
    axes[2].set_ylabel("Equity")
    _save(fig, out_dir / "16_execution_health.png")
    charts.append("16_execution_health.png")


def _chart_capacity(out_dir: Path, cap_main_bucket: pd.DataFrame, cap_rich_bucket: pd.DataFrame, charts: list[str]) -> None:
    if not cap_main_bucket.empty or not cap_rich_bucket.empty:
        fig, axes = plt.subplots(1, 2, figsize=(11, 3.8))
        for axis, bucket, title in [
            (axes[0], cap_main_bucket, "Main: slippage by participation quintile"),
            (axes[1], cap_rich_bucket, "Rich: slippage by participation quintile"),
        ]:
            if bucket is None or bucket.empty:
                axis.axis("off")
                continue
            axis.bar(bucket["bucket"].astype(str), bucket["mean_slip_bps"], color="#1f77b4", alpha=0.8)
            axis.set_title(title)
            axis.set_ylabel("Mean slippage (bps)")
            axis.set_xlabel("Participation quintile")
        _save(fig, out_dir / "17_capacity.png")
        charts.append("17_capacity.png")


def make_charts(
    out_dir: Path,
    *,
    main_data: dict[str, Any],
    boot_trade: dict[str, Any],
    boot_account: dict[str, Any],
    alpha: dict[str, Any],
    stress: pd.DataFrame,
    breakeven: float,
    r_detail: pd.DataFrame,
    r_exit: pd.DataFrame,
    exposure_series: pd.DataFrame,
    risk_table: pd.DataFrame,
    risk_corr: pd.DataFrame,
    excess_by_strategy: pd.DataFrame,
    stress_table: pd.DataFrame,
    execution_outcome: pd.DataFrame,
    stop_table: pd.DataFrame,
    health_transitions: pd.DataFrame,
    rich_equity: pd.Series,
    cap_main_bucket: pd.DataFrame,
    cap_rich_bucket: pd.DataFrame,
) -> list[str]:
    plt.rcParams.update(
        {
            "figure.dpi": 130,
            "savefig.dpi": 150,
            "axes.grid": True,
            "grid.alpha": 0.25,
            "axes.spines.top": False,
            "axes.spines.right": False,
            "font.size": 9,
            "axes.titlesize": 10,
            "axes.labelsize": 9,
            "legend.fontsize": 8,
            "figure.autolayout": True,
        }
    )
    charts: list[str] = []

    _chart_significance(out_dir, boot_trade, boot_account, charts)
    _chart_alpha_beta(out_dir, main_data, alpha, charts)
    _chart_cost_stress(out_dir, stress, breakeven, charts)
    _chart_r_multiple(out_dir, r_detail, r_exit, charts)
    _chart_exposure_risk(out_dir, exposure_series, risk_table, risk_corr, charts)
    _chart_excess_stress(out_dir, excess_by_strategy, stress_table, charts)
    _chart_execution_health(out_dir, execution_outcome, stop_table, health_transitions, rich_equity, charts)
    _chart_capacity(out_dir, cap_main_bucket, cap_rich_bucket, charts)

    return charts


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Trade history deep-dive checks")
    parser.add_argument("--main-dir", required=True)
    parser.add_argument("--rich-dir", required=True)
    parser.add_argument("--ohlcv-dir", default="data/binance/1d")
    parser.add_argument("--out-dir", required=True)
    parser.add_argument("--comparison", default=None)
    return parser.parse_args(argv)


def _trial_sharpes(
    comparison_arg: str | None, main_data: dict[str, Any], rich_data: dict[str, Any]
) -> tuple[list[float], list[float]]:
    """Sharpe ratios of the candidate runs: every trial, and the long-sample (3498d) trials only."""
    comparison_path = Path(comparison_arg).resolve() if comparison_arg else None
    if comparison_path and comparison_path.exists():
        comparison = pd.read_csv(comparison_path)
        trial_sharpes = comparison["sharpe"].dropna().tolist()
    else:
        trial_sharpes = [
            main_data["account"].get("sharpe", np.nan),
            rich_data["account"].get("sharpe", np.nan),
        ]
    long_trials = (
        comparison.loc[comparison["run"].astype(str).str.contains("3498d"), "sharpe"].dropna().tolist()
        if comparison_path and comparison_path.exists()
        else trial_sharpes
    )
    return trial_sharpes, long_trials


def _significance_checks(
    main_data: dict[str, Any], rich_data: dict[str, Any], comparison_arg: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Bootstrap intervals, PSR and deflated Sharpe as payload fragments for (main, rich).

    The bootstrap calls draw from the module-level ``RNG``, so their order is part of the reproducible output.
    """
    main_returns = main_data["account_series"]["returns"]
    rich_returns = rich_data["account_series"]["returns"]
    boot_trade_main = bootstrap_trade_ci(main_data["trades"])
    boot_trade_rich = bootstrap_trade_ci(rich_data["trades"])
    boot_acct_main = block_bootstrap_account(main_data["account_series"]["equity"])
    boot_acct_rich = block_bootstrap_account(rich_data["account_series"]["equity"])
    psr_main = probabilistic_sharpe(main_returns)
    psr_rich = probabilistic_sharpe(rich_returns)

    trial_sharpes, long_trials = _trial_sharpes(comparison_arg, main_data, rich_data)
    dsr_main = deflated_sharpe(main_returns, trial_sharpes)
    dsr_rich = deflated_sharpe(rich_returns, trial_sharpes)
    dsr_main_long = deflated_sharpe(main_returns, long_trials)
    dsr_rich_long = deflated_sharpe(rich_returns, long_trials)
    main_part = {
        "bootstrap_trade": boot_trade_main,
        "bootstrap_account": boot_acct_main,
        "psr": psr_main,
        "deflated_sharpe": dsr_main,
        "deflated_sharpe_long_trials": dsr_main_long,
    }
    rich_part = {
        "bootstrap_trade": boot_trade_rich,
        "bootstrap_account": boot_acct_rich,
        "psr": psr_rich,
        "deflated_sharpe": dsr_rich,
        "deflated_sharpe_long_trials": dsr_rich_long,
    }
    return main_part, rich_part


def _main_checks(
    main_data: dict[str, Any], main_dir: Path, ohlcv_dir: Path, significance: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, pd.DataFrame]]:
    """Run the main-dataset checks; returns the ``main`` payload section and the frames used for charts/CSV."""
    trades = main_data["trades"]
    equity = main_data["account_series"]["equity"]
    benchmark = main_data["benchmark"]

    alpha = alpha_beta(equity, benchmark)
    stress, breakeven, cost_ratio = cost_stress(trades, equity, [1.0, 1.5, 2.0, 2.5, 3.0, 3.5, 4.0, 5.0])
    funding = funding_sensitivity(trades, [0.0001, 0.0003, 0.0005, 0.001])
    recon = reconcile_main(trades, main_data["trade_metrics"], main_data["account"], main_dir / "report.txt")
    exposure, exposure_series = exposure_analysis(main_data["equity_frame"], trades, benchmark)
    risk_table, risk_corr, effective_bets = risk_contribution(trades, equity.index)
    excess_summary, excess_by_strategy = excess_return_analysis(trades, ohlcv_dir, benchmark)
    stress_table = stress_test(equity, benchmark)
    regime_table, trade_regime = regime_analysis(equity, benchmark, trades, ohlcv_dir, main_dir / "benchmark.csv")
    cap_summary, cap_bucket = capacity_analysis(
        main_data["fills"], ohlcv_dir, main_data["account"].get("start_equity", 0.0), rich=False
    )

    section = {
        "account": main_data["account"],
        "trade_metrics": main_data["trade_metrics"],
        "fifo": main_data["fifo_diag"],
        "fill_diag": main_data["fill_diag"],
        **significance,
        "alpha_beta": alpha,
        "cost_stress": _records(stress),
        "breakeven_cost_multiplier": breakeven,
        "cost_ratio": cost_ratio,
        "funding": _records(funding),
        "reconciliation": _records(recon),
        "exposure": exposure,
        "risk_contribution": _records(risk_table),
        "effective_bets": effective_bets,
        "excess_return": excess_summary,
        "excess_by_strategy": _records(excess_by_strategy),
        "stress_test": _records(stress_table),
        "regime": _records(regime_table),
        "trade_regime": _records(trade_regime),
        "capacity": cap_summary,
        "capacity_bucket": _records(cap_bucket),
    }
    frames = {
        "cost_stress": stress,
        "funding": funding,
        "reconciliation": recon,
        "exposure": exposure_series,
        "risk_contribution": risk_table,
        "risk_correlation": risk_corr,
        "excess_by_strategy": excess_by_strategy,
        "stress_test": stress_table,
        "regime": regime_table,
        "capacity": cap_bucket,
    }
    return section, frames


def _rich_checks(
    rich_data: dict[str, Any], rich_dir: Path, ohlcv_dir: Path, significance: dict[str, Any]
) -> tuple[dict[str, Any], dict[str, pd.DataFrame]]:
    """Run the rich-dataset checks; returns the ``rich`` payload section and the frames used for charts/CSV."""
    trades = rich_data["trades"]
    equity = rich_data["account_series"]["equity"]

    alpha = alpha_beta(equity, None)
    stress, breakeven, cost_ratio = cost_stress(trades, equity, [1.0, 2.0, 3.0, 5.0, 8.0, 10.0, 12.0])
    funding = funding_sensitivity(trades, [0.0001, 0.0003, 0.0005, 0.001])
    recon, event_match, position_match = reconcile_rich(
        trades, rich_data["trade_metrics"], rich_data["fifo_diag"], rich_dir
    )
    r_summary, r_detail, r_exit = r_multiple_analysis(rich_dir)
    exposure, exposure_series = exposure_analysis(rich_data["equity_frame"], trades, None)
    cap_summary, cap_bucket = capacity_analysis(
        rich_data["fills"], ohlcv_dir, rich_data["account"].get("start_equity", 0.0), rich=True
    )

    section = {
        "account": rich_data["account"],
        "trade_metrics": rich_data["trade_metrics"],
        "fifo": rich_data["fifo_diag"],
        **significance,
        "alpha_beta": alpha,
        "cost_stress": _records(stress),
        "breakeven_cost_multiplier": breakeven,
        "cost_ratio": cost_ratio,
        "funding": _records(funding),
        "reconciliation": _records(recon),
        "event_match": _records(event_match),
        "position_match": _records(position_match),
        "r_multiple": r_summary,
        "r_exit": _records(r_exit),
        "exposure": exposure,
        "capacity": cap_summary,
        "capacity_bucket": _records(cap_bucket),
    }
    frames = {
        "funding": funding,
        "reconciliation": recon,
        "r_detail": r_detail,
        "r_exit": r_exit,
        "exposure": exposure_series,
        "capacity": cap_bucket,
    }
    return section, frames


def _write_tables(
    out_dir: Path,
    main_section: dict[str, Any],
    main_frames: dict[str, pd.DataFrame],
    rich_frames: dict[str, pd.DataFrame],
    health_transitions: pd.DataFrame,
) -> None:
    for name, frame in [
        ("bootstrap_trade_main", pd.DataFrame([main_section["bootstrap_trade"]]).T.reset_index()),
        ("bootstrap_account_main", pd.DataFrame([main_section["bootstrap_account"]]).T.reset_index()),
        ("cost_stress_main", main_frames["cost_stress"]),
        ("funding_main", main_frames["funding"]),
        ("reconciliation_main", main_frames["reconciliation"]),
        ("risk_contribution_main", main_frames["risk_contribution"]),
        ("excess_by_strategy_main", main_frames["excess_by_strategy"]),
        ("stress_test_main", main_frames["stress_test"]),
        ("regime_main", main_frames["regime"]),
        ("r_exit_rich", rich_frames["r_exit"]),
        ("reconciliation_rich", rich_frames["reconciliation"]),
        ("funding_rich", rich_frames["funding"]),
        ("capacity_main", main_frames["capacity"]),
        ("capacity_rich", rich_frames["capacity"]),
    ]:
        frame.to_csv(out_dir / f"{name}.csv", index=False, encoding="utf-8-sig")

    rich_frames["r_detail"].to_csv(out_dir / "r_multiple_trades.csv", index=False, encoding="utf-8-sig")
    main_frames["risk_correlation"].to_csv(out_dir / "risk_correlation_main.csv", encoding="utf-8-sig")
    main_frames["exposure"].to_csv(out_dir / "exposure_main.csv", encoding="utf-8-sig")
    rich_frames["exposure"].to_csv(out_dir / "exposure_rich.csv", encoding="utf-8-sig")
    health_transitions.to_csv(out_dir / "health_transitions.csv", index=False, encoding="utf-8-sig")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    main_dir = Path(args.main_dir).resolve()
    rich_dir = Path(args.rich_dir).resolve()
    ohlcv_dir = Path(args.ohlcv_dir).resolve()
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    main_data = load_dataset(main_dir / "trades.csv", main_dir / "equity.csv", main_dir / "benchmark.csv")
    rich_data = load_dataset(rich_dir / "trades.csv", rich_dir / "equity_engine.csv", None)
    rich_equity = rich_data["account_series"]["equity"]

    significance_main, significance_rich = _significance_checks(main_data, rich_data, args.comparison)
    main_section, main_frames = _main_checks(main_data, main_dir, ohlcv_dir, significance_main)
    rich_section, rich_frames = _rich_checks(rich_data, rich_dir, ohlcv_dir, significance_rich)
    execution_outcome, stop_table, allocation_table, exec_extra = execution_analysis(rich_dir)
    health_transitions, health_summary = health_analysis(rich_dir, rich_equity)

    charts = make_charts(
        out_dir,
        main_data=main_data,
        boot_trade=main_section["bootstrap_trade"],
        boot_account=main_section["bootstrap_account"],
        alpha=main_section["alpha_beta"],
        stress=main_frames["cost_stress"],
        breakeven=main_section["breakeven_cost_multiplier"],
        r_detail=rich_frames["r_detail"],
        r_exit=rich_frames["r_exit"],
        exposure_series=main_frames["exposure"],
        risk_table=main_frames["risk_contribution"],
        risk_corr=main_frames["risk_correlation"],
        excess_by_strategy=main_frames["excess_by_strategy"],
        stress_table=main_frames["stress_test"],
        execution_outcome=execution_outcome,
        stop_table=stop_table,
        health_transitions=health_transitions,
        rich_equity=rich_equity,
        cap_main_bucket=main_frames["capacity"],
        cap_rich_bucket=rich_frames["capacity"],
    )

    payload = {
        "main": main_section,
        "rich": rich_section,
        "execution": {
            "outcomes": _records(execution_outcome),
            "stops": _records(stop_table),
            "allocation": _records(allocation_table),
            **exec_extra,
        },
        "health": health_summary,
        "charts": charts,
    }
    (out_dir / "deep_metrics.json").write_text(
        json.dumps(_json_safe(payload), ensure_ascii=False, indent=2), encoding="utf-8"
    )
    _write_tables(out_dir, main_section, main_frames, rich_frames, health_transitions)

    print(f"[ok] main: PF={main_data['trade_metrics']['profit_factor']:.3f} "
          f"Sharpe={main_data['account']['sharpe']:.3f} breakeven={main_section['breakeven_cost_multiplier']:.2f}x")
    print(f"[ok] rich: PF={rich_data['trade_metrics']['profit_factor']:.3f} "
          f"Sharpe={rich_data['account']['sharpe']:.3f} breakeven={rich_section['breakeven_cost_multiplier']:.2f}x")
    print(f"[ok] main PSR={main_section['psr'].get('psr')} "
          f"DSR={main_section['deflated_sharpe'].get('deflated_sharpe_probability')}")
    print(f"[ok] alpha/beta={main_section['alpha_beta'].get('alpha_annualized')}/{main_section['alpha_beta'].get('beta')}")
    print(f"[ok] main excess={main_section['excess_return'].get('avg_excess')} "
          f"coverage={main_section['excess_return'].get('coverage_ratio')}")
    print(f"[ok] output={out_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

