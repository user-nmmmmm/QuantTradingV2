"""交易历史日志的数据建模、FIFO 配对与绩效/成本分析。

该脚本面向本仓库 ``trades.csv`` / ``equity.csv`` 形式的回测日志：

1. 统一清洗成交明细（兼容 legacy 与 rich 两种 schema）；
2. 按 symbol 使用 FIFO 配对开平仓，重建逐笔闭合交易；
3. 计算持仓时间、毛收益率、净收益率、手续费与滑点；
4. 从 equity 曲线计算累计收益、胜率、盈亏比、最大回撤、Sharpe 等；
5. 结合日线 OHLCV 生成入场时的价格/波动/趋势特征；
6. 统计滑点与成交时段（星期/月份/季度；若日志含小时则按 UTC 时段）的关系；
7. 输出 CSV、PNG 与 Markdown 报告。

用法示例::

    python analysis/trade_history_analysis.py \
        --trades docs/baseline/phase0/archived_reports/20260824_170434_3498d_10Syms_Ret18.2pct/trades.csv \
        --equity docs/baseline/phase0/archived_reports/20260824_170434_3498d_10Syms_Ret18.2pct/equity.csv \
        --benchmark docs/baseline/phase0/archived_reports/20260824_170434_3498d_10Syms_Ret18.2pct/benchmark.csv \
        --ohlcv-dir data/binance/1d \
        --out-dir reports/trade_history_analysis/main_10syms \
        --label 3498d_10Syms
"""

from __future__ import annotations

import argparse
import json
import math
import re
from collections import deque
from pathlib import Path
from typing import Any, Callable, Iterable

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

PERIODS_PER_YEAR = 365.25
BUY_SIDES = {"buy", "cover"}
SELL_SIDES = {"sell", "short"}
VALID_SIDES = BUY_SIDES | SELL_SIDES


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------


def _safe_float(value: Any) -> float | None:
    try:
        out = float(value)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _normalize_symbol(value: Any) -> str:
    """Blank or missing symbols become ``""`` so that ``_validate_fills`` rejects them."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return ""
    text = str(value).strip().upper()
    if text in {"NAN", "NONE", "NULL", "<NA>"}:
        return ""
    return text.replace("/", "-")


def _normalize_time(series: pd.Series) -> pd.Series:
    out = pd.to_datetime(series, errors="coerce", utc=True)
    return out.dt.tz_localize(None)


def _pick_column(frame: pd.DataFrame, names: Iterable[str]) -> pd.Series | None:
    for name in names:
        if name in frame.columns:
            return frame[name]
    return None


def _parse_modeled_total(text: Any) -> float | None:
    if not isinstance(text, str):
        return None
    match = re.search(r"['\"]modeled_total['\"]\s*:\s*(?:np\.float64\()?([-+0-9.eE]+)", text)
    return _safe_float(match.group(1)) if match else None


def _fmt_money(value: Any, digits: int = 2) -> str:
    number = _safe_float(value)
    if number is None:
        return "—"
    return f"{number:,.{digits}f}"


def _fmt_pct(value: Any, digits: int = 2) -> str:
    number = _safe_float(value)
    if number is None:
        return "—"
    return f"{number * 100:,.{digits}f}%"


def _fmt_num(value: Any, digits: int = 2) -> str:
    number = _safe_float(value)
    if number is None:
        return "—"
    return f"{number:,.{digits}f}"


def _md_table(frame: pd.DataFrame, max_rows: int | None = None) -> str:
    """把 DataFrame 渲染成轻量 Markdown 表格（不依赖 tabulate）。"""
    if frame is None or frame.empty:
        return "_（无数据）_"
    view = frame if max_rows is None else frame.head(max_rows)
    columns = [str(col) for col in view.columns]
    lines = ["| " + " | ".join(columns) + " |", "|" + "|".join(["---"] * len(columns)) + "|"]
    for row in view.itertuples(index=False, name=None):
        cells = []
        for value in row:
            if isinstance(value, (float, np.floating)):
                if not math.isfinite(float(value)):
                    cells.append("—")
                else:
                    cells.append(f"{float(value):,.4f}".rstrip("0").rstrip("."))
            elif isinstance(value, (int, np.integer)):
                cells.append(f"{int(value):,}")
            elif value is None or (isinstance(value, float) and pd.isna(value)):
                cells.append("—")
            else:
                cells.append(str(value).replace("|", "\\|"))
        lines.append("| " + " | ".join(cells) + " |")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 成交明细清洗
# ---------------------------------------------------------------------------


def _normalize_fill_columns(raw: pd.DataFrame) -> pd.DataFrame:
    """把 legacy / rich 两种 schema 的原始列映射到统一字段。"""
    frame = pd.DataFrame(index=raw.index)
    frame["source_row"] = np.arange(len(raw), dtype=int)
    frame["order_id"] = _pick_column(raw, ["order_id", "client_order_id", "id"]).astype(str)
    frame["symbol"] = _pick_column(raw, ["symbol"]).map(_normalize_symbol)
    frame["side"] = _pick_column(raw, ["side"]).astype(str).str.lower().str.strip()

    frame["fill_time"] = _normalize_time(_pick_column(raw, ["fill_time", "timestamp", "executed_at"]))
    signal = _pick_column(raw, ["signal_time", "signal_at"])
    frame["signal_time"] = _normalize_time(signal) if signal is not None else pd.NaT

    for column, names in {
        "qty": ["qty", "fill_qty", "quantity"],
        "fill_price": ["fill_price", "price"],
        "commission": ["commission", "fee"],
    }.items():
        source = _pick_column(raw, names)
        frame[column] = pd.to_numeric(source, errors="coerce") if source is not None else np.nan

    theoretical = _pick_column(raw, ["theoretical_price", "reference_price"])
    frame["theoretical_price"] = (
        pd.to_numeric(theoretical, errors="coerce") if theoretical is not None else np.nan
    )
    slip = _pick_column(raw, ["slip", "slippage_price", "unit_slip"])
    frame["slip_reported"] = pd.to_numeric(slip, errors="coerce") if slip is not None else np.nan

    strategy = _pick_column(raw, ["strategy_id", "strategy", "owner"])
    frame["strategy"] = (
        strategy.fillna("Unknown").astype(str).str.strip().replace({"": "Unknown", "nan": "Unknown"})
        if strategy is not None
        else "Unknown"
    )
    exit_reason = _pick_column(raw, ["exit_reason", "close_reason"])
    frame["exit_reason"] = (
        exit_reason.fillna("").astype(str).str.strip() if exit_reason is not None else ""
    )
    maker = _pick_column(raw, ["is_maker", "maker"])
    frame["is_maker"] = maker.astype(str).str.lower().isin({"true", "1", "yes"}) if maker is not None else False

    for optional in [
        "spread_bps",
        "spread_slippage_rate",
        "volatility_slippage_rate",
        "impact_slippage_rate",
        "participation_rate",
        "account_mode",
    ]:
        source = raw[optional] if optional in raw.columns else None
        if source is not None:
            if optional in {"account_mode"}:
                frame[optional] = source.astype(str)
            else:
                frame[optional] = pd.to_numeric(source, errors="coerce")

    if "costs" in raw.columns:
        frame["modeled_total"] = raw["costs"].map(_parse_modeled_total)
    else:
        frame["modeled_total"] = np.nan
    return frame


def _validate_fills(frame: pd.DataFrame) -> list[str]:
    """基础校验：写入 ``is_valid`` 列，并返回无效行的原因列表。"""
    valid = (
        frame["fill_time"].notna()
        & frame["symbol"].notna()
        & frame["symbol"].ne("")
        & frame["side"].isin(VALID_SIDES)
        & frame["qty"].gt(0)
        & frame["fill_price"].gt(0)
        & frame["commission"].ge(0)
    )
    reasons = np.select(
        [
            frame["fill_time"].isna(),
            frame["symbol"].isna() | frame["symbol"].eq(""),
            ~frame["side"].isin(VALID_SIDES),
            ~frame["qty"].gt(0),
            ~frame["fill_price"].gt(0),
            ~frame["commission"].ge(0),
        ],
        [
            "invalid_fill_time",
            "missing_symbol",
            "invalid_side",
            "invalid_qty",
            "invalid_fill_price",
            "invalid_commission",
        ],
        default="invalid_row",
    )
    frame["is_valid"] = valid
    return sorted({f"row:{row}:{reason}" for row, reason in zip(frame.index[~valid], reasons[~valid])})


def _add_cost_columns(frame: pd.DataFrame) -> None:
    """参考价：优先 theoretical_price；否则按买卖方向剔除不利滑点。"""
    reported_slip = frame["slip_reported"].abs()
    buy_side = frame["side"].isin(BUY_SIDES)
    implied_reference = np.where(
        buy_side, frame["fill_price"] - reported_slip, frame["fill_price"] + reported_slip
    )
    has_theoretical = frame["theoretical_price"].gt(0) & frame["theoretical_price"].notna()
    frame["reference_price"] = np.where(
        has_theoretical, frame["theoretical_price"], implied_reference
    )
    frame.loc[~frame["is_valid"], "reference_price"] = np.nan

    frame["slip_unit"] = (frame["fill_price"] - frame["reference_price"]).abs()
    frame["slip_bps"] = (frame["slip_unit"] / frame["reference_price"] * 1e4).round(8)
    frame["notional"] = frame["fill_price"] * frame["qty"]
    frame["commission_bps"] = (frame["commission"] / frame["notional"] * 1e4).round(8)
    frame["total_cost_bps"] = (frame["slip_bps"] + frame["commission_bps"]).round(8)


def _hour_bucket(hour: float) -> str:
    if pd.isna(hour):
        return "unknown"
    if 0 <= hour < 8:
        return "Asia/UTC+0-8"
    if 8 <= hour < 16:
        return "Europe/UTC+8-16"
    return "US/UTC+16-24"


def _add_time_columns(frame: pd.DataFrame) -> bool:
    """写入时间维度列；返回日志是否带有日内时间。"""
    frame["fill_date"] = frame["fill_time"].dt.normalize()
    frame["signal_date"] = frame["signal_time"].dt.normalize()
    frame["year"] = frame["fill_time"].dt.year
    frame["month"] = frame["fill_time"].dt.month
    frame["quarter"] = frame["fill_time"].dt.quarter
    frame["weekday"] = frame["fill_time"].dt.day_of_week
    frame["weekday_name"] = frame["fill_time"].dt.day_name()
    frame["hour"] = frame["fill_time"].dt.hour
    frame["minute"] = frame["fill_time"].dt.minute
    has_intraday = bool(((frame["hour"] != 0) | (frame["minute"] != 0)).any())
    frame["session"] = (
        frame["hour"].map(_hour_bucket) if has_intraday else frame["weekday_name"]
    )
    return has_intraday


def load_fills(path: Path) -> tuple[pd.DataFrame, dict[str, Any]]:
    """读取并规范化成交明细。"""
    raw = pd.read_csv(path, low_memory=False, encoding="utf-8-sig")
    frame = _normalize_fill_columns(raw)
    invalid_reasons = _validate_fills(frame)
    _add_cost_columns(frame)
    has_intraday = _add_time_columns(frame)

    diagnostics = {
        "rows": int(len(frame)),
        "valid_fills": int(frame["is_valid"].sum()),
        "invalid_fills": int((~frame["is_valid"]).sum()),
        "invalid_reasons": invalid_reasons[:50],
        "unique_orders": int(frame["order_id"].nunique()),
        "symbols": int(frame["symbol"].nunique()),
        "strategies": sorted(frame.loc[frame["is_valid"], "strategy"].unique().tolist()),
        "start": str(frame["fill_time"].min()),
        "end": str(frame["fill_time"].max()),
        "has_intraday_time": has_intraday,
        "sides": frame["side"].value_counts().to_dict(),
        "annualized_session_proxy": "hour" if has_intraday else "weekday",
        "total_commission": float(frame.loc[frame["is_valid"], "commission"].sum()),
        "total_notional": float(frame.loc[frame["is_valid"], "notional"].sum()),
    }
    return frame.loc[frame["is_valid"]].reset_index(drop=True), diagnostics


# ---------------------------------------------------------------------------
# FIFO 配对
# ---------------------------------------------------------------------------


def _make_trade(
    symbol: str, lot: dict[str, Any], fill: pd.Series, matched: float, direction: str, dust_notional: float
) -> dict[str, Any]:
    """把一个开仓 lot 与一笔平仓成交配对成一条闭合交易记录。"""
    entry_price = float(lot["price"])
    exit_price = float(fill["fill_price"])
    entry_ref = float(lot["reference_price"])
    exit_ref = float(fill["reference_price"])
    if direction == "long":
        gross_fill = (exit_price - entry_price) * matched
        gross_reference = (exit_ref - entry_ref) * matched
    else:
        gross_fill = (entry_price - exit_price) * matched
        gross_reference = (entry_ref - exit_ref) * matched

    entry_notional = entry_price * matched
    commission = (float(lot["unit_commission"]) + float(fill["commission"]) / float(fill["qty"])) * matched
    slippage = (float(lot["unit_slip"]) + float(fill["slip_unit"])) * matched
    net_pnl = gross_fill - commission
    net_pnl_allcost = gross_reference - commission - slippage
    holding_seconds = (fill["fill_time"] - lot["entry_time"]).total_seconds()
    return {
        "symbol": symbol,
        "direction": direction,
        "entry_strategy": lot["strategy"],
        "exit_strategy": fill["strategy"],
        "exit_reason": fill["exit_reason"],
        "entry_order_id": lot["order_id"],
        "exit_order_id": fill["order_id"],
        "entry_time": lot["entry_time"],
        "exit_time": fill["fill_time"],
        "holding_days": holding_seconds / 86400.0,
        "holding_hours": holding_seconds / 3600.0,
        "qty": matched,
        "entry_price": entry_price,
        "exit_price": exit_price,
        "entry_reference_price": entry_ref,
        "exit_reference_price": exit_ref,
        "entry_notional": entry_notional,
        "exit_notional": exit_price * matched,
        "gross_pnl_fill": gross_fill,
        "gross_pnl_reference": gross_reference,
        "commission": commission,
        "slippage": slippage,
        "net_pnl": net_pnl,
        "net_pnl_allcost": net_pnl_allcost,
        "gross_return": gross_reference / entry_notional if entry_notional else np.nan,
        "gross_return_fill": gross_fill / entry_notional if entry_notional else np.nan,
        "slippage_return": slippage / entry_notional if entry_notional else np.nan,
        "commission_return": commission / entry_notional if entry_notional else np.nan,
        "net_return": net_pnl / entry_notional if entry_notional else np.nan,
        "cost_bps": (commission + slippage) / entry_notional * 1e4 if entry_notional else np.nan,
        "entry_date": pd.Timestamp(lot["entry_time"]).normalize(),
        "exit_date": pd.Timestamp(fill["fill_time"]).normalize(),
        "is_dust": entry_notional < dust_notional,
    }


def _close_against(
    stack: deque[dict[str, Any]],
    fill: pd.Series,
    direction: str,
    symbol: str,
    closed: list[dict[str, Any]],
    dust_notional: float,
) -> float:
    """用一笔成交按 FIFO 平掉 ``stack`` 中的 lot；返回未被消耗的剩余数量。"""
    remaining = float(fill["qty"])
    while remaining > 1e-12 and stack:
        lot = stack.popleft()
        matched = min(remaining, lot["qty"])
        closed.append(_make_trade(symbol, lot, fill, matched, direction, dust_notional))
        remaining -= matched
        if lot["qty"] > matched:
            lot["qty"] -= matched
            stack.appendleft(lot)
    return remaining


def _match_symbol_fills(
    symbol: str,
    group: pd.DataFrame,
    closed: list[dict[str, Any]],
    open_lots: list[dict[str, Any]],
    dust_notional: float,
) -> None:
    """对单个 symbol 的成交序列做 FIFO 配对，结果追加到 ``closed`` / ``open_lots``。"""
    long_stack: deque[dict[str, Any]] = deque()
    short_stack: deque[dict[str, Any]] = deque()

    for _, fill in group.iterrows():
        side = str(fill["side"])
        qty = float(fill["qty"])
        lot_base = {
            "price": float(fill["fill_price"]),
            "reference_price": float(fill["reference_price"]),
            "unit_commission": float(fill["commission"]) / qty,
            "unit_slip": float(fill["slip_unit"]),
            "entry_time": fill["fill_time"],
            "strategy": fill["strategy"],
            "order_id": fill["order_id"],
        }

        if side in BUY_SIDES:
            remaining = _close_against(short_stack, fill, "short", symbol, closed, dust_notional)
            if remaining > 1e-12:
                long_stack.append({**lot_base, "qty": remaining})
        elif side == "sell":
            remaining = _close_against(long_stack, fill, "long", symbol, closed, dust_notional)
            if remaining > 1e-12:
                short_stack.append({**lot_base, "qty": remaining})
        elif side == "short":
            short_stack.append({**lot_base, "qty": qty})

    for lot in long_stack:
        open_lots.append({"symbol": symbol, "direction": "long", **lot})
    for lot in short_stack:
        open_lots.append({"symbol": symbol, "direction": "short", **lot})


def _fifo_diagnostics(
    trades: pd.DataFrame, open_lots: list[dict[str, Any]], dust_notional: float
) -> dict[str, Any]:
    open_frame = pd.DataFrame(open_lots)
    return {
        "closed_trades": int(len(trades)),
        "dust_trades": int(trades["is_dust"].sum()),
        "economically_meaningful_trades": int((~trades["is_dust"]).sum()),
        "open_lots": int(len(open_frame)),
        "open_lot_notional": float((open_frame["qty"] * open_frame["price"]).sum())
        if not open_frame.empty
        else 0.0,
        "residual_open_lots": (
            open_frame.assign(notional=open_frame["qty"] * open_frame["price"])
            .loc[lambda d: d["notional"] > dust_notional, ["symbol", "direction", "qty", "price", "entry_time", "notional"]]
            .to_dict("records")
            if not open_frame.empty
            else []
        ),
        "gross_pnl_fill": float(trades["gross_pnl_fill"].sum()),
        "gross_pnl_reference": float(trades["gross_pnl_reference"].sum()),
        "commission": float(trades["commission"].sum()),
        "slippage": float(trades["slippage"].sum()),
        "net_pnl": float(trades["net_pnl"].sum()),
        "net_pnl_allcost": float(trades["net_pnl_allcost"].sum()),
    }


def reconstruct_fifo(fills: pd.DataFrame, *, dust_notional: float = 1.0) -> tuple[pd.DataFrame, dict[str, Any]]:
    """按 symbol 使用 FIFO 重建闭合交易。

    规则与 ``backtest/reporting/trades.py`` 保持一致：

    - ``buy`` 先平空头，剩余开多头；
    - ``sell`` 先平多头，剩余开空头；
    - ``short`` 开空头；``cover`` 平空头，剩余开多头。
    """
    ordered = fills.sort_values(["fill_time", "source_row"], kind="stable")
    closed: list[dict[str, Any]] = []
    open_lots: list[dict[str, Any]] = []

    for symbol, group in ordered.groupby("symbol", sort=False):
        _match_symbol_fills(str(symbol), group, closed, open_lots, dust_notional)

    trades = pd.DataFrame(closed)
    if trades.empty:
        return trades, {"closed_trades": 0, "open_lots": len(open_lots)}

    trades = trades.sort_values(["exit_time", "entry_time", "symbol"], kind="stable").reset_index(drop=True)
    trades.insert(0, "trade_id", [f"T{idx:06d}" for idx in range(1, len(trades) + 1)])
    trades["holding_bucket"] = pd.cut(
        trades["holding_days"].clip(lower=0),
        bins=[-0.0001, 1, 3, 7, 14, 30, 90, 365, np.inf],
        labels=["<=1d", "1-3d", "3-7d", "7-14d", "14-30d", "30-90d", "90-365d", ">365d"],
    )
    return trades, _fifo_diagnostics(trades, open_lots, dust_notional)


# ---------------------------------------------------------------------------
# 账户与交易指标
# ---------------------------------------------------------------------------


def load_equity(path: Path) -> pd.DataFrame:
    frame = pd.read_csv(path, encoding="utf-8-sig")
    time_column = next((c for c in ["timestamp", "date", "time"] if c in frame.columns), None)
    if time_column is None:
        raise ValueError(f"equity file missing timestamp column: {path}")
    frame["timestamp"] = _normalize_time(frame[time_column])
    frame = frame.dropna(subset=["timestamp"]).sort_values("timestamp").drop_duplicates("timestamp")
    for column in ["equity", "cash", "gross_exposure", "net_exposure"]:
        if column in frame.columns:
            frame[column] = pd.to_numeric(frame[column], errors="coerce")
    return frame.reset_index(drop=True)


def drawdown_episodes(equity: pd.Series, top: int = 8) -> pd.DataFrame:
    """识别权益曲线的回撤区间。"""
    if equity.empty:
        return pd.DataFrame()
    episodes: list[dict[str, Any]] = []
    in_episode = False
    peak_time = equity.index[0]
    peak_value = equity.iloc[0]
    trough_time = equity.index[0]
    trough_value = equity.iloc[0]

    for timestamp, value in equity.items():
        if not in_episode:
            if value >= peak_value:
                peak_time, peak_value = timestamp, value
            elif value < peak_value:
                in_episode = True
                trough_time, trough_value = timestamp, value
        else:
            if value < trough_value:
                trough_time, trough_value = timestamp, value
            if value >= peak_value:
                episodes.append(
                    {
                        "peak": peak_time,
                        "trough": trough_time,
                        "recovery": timestamp,
                        "peak_value": peak_value,
                        "trough_value": trough_value,
                        "depth_pct": trough_value / peak_value - 1.0,
                        "depth_amount": trough_value - peak_value,
                        "duration_days": (trough_time - peak_time).days,
                        "recovery_days": (timestamp - trough_time).days,
                        "open": False,
                    }
                )
                in_episode = False
                peak_time, peak_value = timestamp, value

    if in_episode:
        episodes.append(
            {
                "peak": peak_time,
                "trough": trough_time,
                "recovery": pd.NaT,
                "peak_value": peak_value,
                "trough_value": trough_value,
                "depth_pct": trough_value / peak_value - 1.0,
                "depth_amount": trough_value - peak_value,
                "duration_days": (trough_time - peak_time).days,
                "recovery_days": np.nan,
                "open": True,
            }
        )
    frame = pd.DataFrame(episodes)
    if frame.empty:
        return frame
    return frame.sort_values("depth_pct").head(top).reset_index(drop=True)


def compute_account_metrics(equity_frame: pd.DataFrame) -> tuple[dict[str, Any], dict[str, Any]]:
    equity = equity_frame.set_index("timestamp")["equity"].dropna()
    equity = equity[equity > 0]
    returns = equity.pct_change().replace([np.inf, -np.inf], np.nan).dropna()
    start_value = float(equity.iloc[0])
    end_value = float(equity.iloc[-1])
    total_return = end_value / start_value - 1.0
    days = max((equity.index[-1] - equity.index[0]).days, 1)
    years = days / PERIODS_PER_YEAR
    cagr = (end_value / start_value) ** (1.0 / years) - 1.0 if years > 0 else np.nan

    volatility = float(returns.std(ddof=1) * math.sqrt(PERIODS_PER_YEAR)) if len(returns) > 1 else np.nan
    sharpe = (
        float(returns.mean() / returns.std(ddof=1) * math.sqrt(PERIODS_PER_YEAR))
        if len(returns) > 1 and returns.std(ddof=1) > 0
        else np.nan
    )
    downside = returns[returns < 0]
    sortino = (
        float(returns.mean() / downside.std(ddof=1) * math.sqrt(PERIODS_PER_YEAR))
        if len(downside) > 1 and downside.std(ddof=1) > 0
        else np.nan
    )

    running_peak = equity.cummax()
    drawdown = equity / running_peak - 1.0
    mdd = float(drawdown.min())
    mdd_time = drawdown.idxmin()
    peak_series = equity.loc[:mdd_time]
    peak_time = peak_series.idxmax()
    peak_value = float(peak_series.max())
    after_trough = equity.loc[mdd_time:]
    recovery_candidates = after_trough[after_trough >= peak_value]
    recovery_time = recovery_candidates.index[0] if len(recovery_candidates) else pd.NaT

    monthly = equity.resample("ME").last().pct_change().dropna()
    year_end = equity.resample("YE").last()
    year_returns = year_end.pct_change()
    if len(year_end):
        year_returns.iloc[0] = year_end.iloc[0] / start_value - 1.0

    metrics = {
        "start": str(equity.index[0].date()),
        "end": str(equity.index[-1].date()),
        "days": int(days),
        "start_equity": start_value,
        "end_equity": end_value,
        "total_return": float(total_return),
        "cagr": float(cagr),
        "annualized_volatility": volatility,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown": mdd,
        "max_drawdown_amount": float(equity.loc[mdd_time] - peak_value),
        "max_drawdown_peak": str(peak_time.date()),
        "max_drawdown_trough": str(mdd_time.date()),
        "max_drawdown_recovery": str(recovery_time.date()) if pd.notna(recovery_time) else None,
        "max_drawdown_duration_days": int((mdd_time - peak_time).days),
        "max_drawdown_recovery_days": int((recovery_time - mdd_time).days) if pd.notna(recovery_time) else None,
        "current_drawdown": float(drawdown.iloc[-1]),
        "underwater_ratio": float((drawdown < 0).mean()),
        "calmar": float(cagr / abs(mdd)) if mdd < 0 else np.nan,
        "best_day": float(returns.max()) if len(returns) else np.nan,
        "worst_day": float(returns.min()) if len(returns) else np.nan,
        "positive_day_ratio": float((returns > 0).mean()) if len(returns) else np.nan,
        "avg_monthly_return": float(monthly.mean()) if len(monthly) else np.nan,
        "monthly_return_std": float(monthly.std(ddof=1)) if len(monthly) > 1 else np.nan,
        "monthly_samples": int(len(monthly)),
        "yearly_returns": {
            str(pd.Timestamp(timestamp).year): float(value)
            for timestamp, value in year_returns.items()
        },
        "monthly_returns": {
            str(timestamp.date()): float(value) for timestamp, value in monthly.items()
        },
    }

    if "cash" in equity_frame.columns:
        cash = equity_frame.set_index("timestamp")["cash"].reindex(equity.index).ffill()
        invested = (1.0 - cash / equity).clip(lower=0, upper=5)
        metrics["average_invested_ratio"] = float(invested.mean())
        metrics["max_invested_ratio"] = float(invested.max())

    series = {
        "equity": equity,
        "returns": returns,
        "drawdown": drawdown,
        "monthly_returns": monthly,
        "yearly_returns": year_returns,
        "drawdown_episodes": drawdown_episodes(equity),
        "rolling_sharpe_90": (
            returns.rolling(90).mean() / returns.rolling(90).std(ddof=1) * math.sqrt(PERIODS_PER_YEAR)
        ),
        "rolling_return_90": equity.pct_change(90),
    }
    return metrics, series


def _profit_factor(values: pd.Series) -> float:
    gains = values[values > 0].sum()
    losses = values[values < 0].sum()
    if losses < 0:
        return float(gains / abs(losses))
    return float("inf") if gains > 0 else np.nan


def _max_consecutive(flags: pd.Series) -> int:
    best = current = 0
    for flag in flags.fillna(False):
        current = current + 1 if flag else 0
        best = max(best, current)
    return int(best)


def compute_trade_metrics(trades: pd.DataFrame, *, include_dust: bool = False) -> dict[str, Any]:
    data = trades.copy()
    if not include_dust and "is_dust" in data.columns:
        data = data.loc[~data["is_dust"]]
    data = data.dropna(subset=["net_pnl"])
    if data.empty:
        return {"trades": 0}

    net = data["net_pnl"]
    wins = net > 0
    losses = net < 0
    breakeven = net == 0
    gross_profit = float(net[wins].sum())
    gross_loss = float(net[losses].sum())
    pf = _profit_factor(net)
    avg_win = float(net[wins].mean()) if wins.any() else np.nan
    avg_loss = float(net[losses].mean()) if losses.any() else np.nan
    std = float(net.std(ddof=1)) if len(net) > 1 else np.nan
    sqn = float(math.sqrt(len(net)) * net.mean() / std) if std and std > 0 else np.nan

    returns = data["net_return"].replace([np.inf, -np.inf], np.nan).dropna()
    gross_returns = data["gross_return"].replace([np.inf, -np.inf], np.nan).dropna()
    holding = data["holding_days"].clip(lower=0)

    sorted_net = net.sort_values(ascending=False)
    positive_total = float(sorted_net[sorted_net > 0].sum())
    top10_count = max(1, int(math.ceil(len(sorted_net) * 0.10)))
    top10_share = float(sorted_net.head(top10_count).clip(lower=0).sum() / positive_total) if positive_total > 0 else np.nan

    metrics = {
        "trades": int(len(data)),
        "wins": int(wins.sum()),
        "losses": int(losses.sum()),
        "breakeven": int(breakeven.sum()),
        "win_rate": float(wins.mean()),
        "gross_profit": gross_profit,
        "gross_loss": gross_loss,
        "profit_factor": pf,
        "profit_factor_finite": bool(math.isfinite(pf)),
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "payoff_ratio": float(avg_win / abs(avg_loss)) if avg_loss and avg_loss < 0 else np.nan,
        "expectancy": float(net.mean()),
        "net_pnl": float(net.sum()),
        "gross_pnl_fill": float(data["gross_pnl_fill"].sum()),
        "gross_pnl_reference": float(data["gross_pnl_reference"].sum()),
        "total_commission": float(data["commission"].sum()),
        "total_slippage": float(data["slippage"].sum()),
        "commission_per_trade": float(data["commission"].mean()),
        "slippage_per_trade": float(data["slippage"].mean()),
        "cost_bps_mean": float(data["cost_bps"].mean()),
        "cost_bps_median": float(data["cost_bps"].median()),
        "net_return_mean": float(returns.mean()) if len(returns) else np.nan,
        "net_return_median": float(returns.median()) if len(returns) else np.nan,
        "net_return_std": float(returns.std(ddof=1)) if len(returns) > 1 else np.nan,
        "gross_return_mean": float(gross_returns.mean()) if len(gross_returns) else np.nan,
        "gross_return_median": float(gross_returns.median()) if len(gross_returns) else np.nan,
        "best_trade": float(net.max()),
        "worst_trade": float(net.min()),
        "avg_holding_days": float(holding.mean()),
        "median_holding_days": float(holding.median()),
        "p90_holding_days": float(holding.quantile(0.90)),
        "max_holding_days": float(holding.max()),
        "sqn": sqn,
        "max_consecutive_wins": _max_consecutive(wins),
        "max_consecutive_losses": _max_consecutive(losses),
        "top10pct_profit_share": top10_share,
        "long_trades": int((data["direction"] == "long").sum()),
        "short_trades": int((data["direction"] == "short").sum()),
        "long_net_pnl": float(data.loc[data["direction"] == "long", "net_pnl"].sum()),
        "short_net_pnl": float(data.loc[data["direction"] == "short", "net_pnl"].sum()),
        "long_win_rate": float((data.loc[data["direction"] == "long", "net_pnl"] > 0).mean())
        if (data["direction"] == "long").any()
        else np.nan,
        "short_win_rate": float((data.loc[data["direction"] == "short", "net_pnl"] > 0).mean())
        if (data["direction"] == "short").any()
        else np.nan,
    }
    return metrics


def summarize_groups(trades: pd.DataFrame, by: str | list[str], *, min_trades: int = 1) -> pd.DataFrame:
    data = trades.loc[~trades["is_dust"]].copy()
    keys = [by] if isinstance(by, str) else by

    def aggregate(group: pd.DataFrame) -> pd.Series:
        net = group["net_pnl"]
        return pd.Series(
            {
                "trades": int(len(group)),
                "wins": int((net > 0).sum()),
                "win_rate": float((net > 0).mean()) if len(group) else np.nan,
                "net_pnl": float(net.sum()),
                "gross_profit": float(net[net > 0].sum()),
                "gross_loss": float(net[net < 0].sum()),
                "profit_factor": _profit_factor(net),
                "avg_net_return": float(group["net_return"].mean()),
                "median_net_return": float(group["net_return"].median()),
                "avg_holding_days": float(group["holding_days"].mean()),
                "median_holding_days": float(group["holding_days"].median()),
                "total_commission": float(group["commission"].sum()),
                "total_slippage": float(group["slippage"].sum()),
                "avg_notional": float(group["entry_notional"].mean()),
            }
        )

    summary = data.groupby(keys, dropna=False).apply(aggregate, include_groups=False).reset_index()
    summary = summary.loc[summary["trades"] >= min_trades]
    total_net = summary["net_pnl"].sum()
    summary["share_of_net"] = summary["net_pnl"] / total_net if total_net else np.nan
    return summary.sort_values("net_pnl", ascending=False).reset_index(drop=True)


# ---------------------------------------------------------------------------
# 价格/市场特征
# ---------------------------------------------------------------------------


def _price_features(frame: pd.DataFrame) -> pd.DataFrame:
    data = frame.copy()
    data["date"] = _normalize_time(data["timestamp"]).dt.normalize()
    data = data.dropna(subset=["date"]).sort_values("date").drop_duplicates("date").set_index("date")
    for column in ["open", "high", "low", "close", "volume"]:
        data[column] = pd.to_numeric(data[column], errors="coerce")
    close = data["close"].where(data["close"] > 0)
    returns = close.pct_change()
    high = data["high"].where(data["high"] > 0)
    low = data["low"].where(data["low"] > 0)
    previous_close = close.shift(1)
    true_range = pd.concat(
        [(high - low).abs(), (high - previous_close).abs(), (low - previous_close).abs()], axis=1
    ).max(axis=1)
    rolling_max_90 = close.rolling(90, min_periods=20).max()
    rolling_min_90 = close.rolling(90, min_periods=20).min()
    volume_mean = data["volume"].rolling(20, min_periods=10).mean()
    volume_std = data["volume"].rolling(20, min_periods=10).std(ddof=1)

    data["ret_1d"] = returns
    data["ret_20d"] = close.pct_change(20)
    data["ret_60d"] = close.pct_change(60)
    data["vol_20d"] = returns.rolling(20, min_periods=10).std(ddof=1) * math.sqrt(PERIODS_PER_YEAR)
    data["atr_14d_pct"] = true_range.rolling(14, min_periods=7).mean() / close
    data["ma_20d"] = close.rolling(20, min_periods=10).mean()
    data["ma_60d"] = close.rolling(60, min_periods=20).mean()
    data["ma_60d_dist"] = close / data["ma_60d"] - 1.0
    data["price_percentile_90d"] = (close - rolling_min_90) / (rolling_max_90 - rolling_min_90)
    data["drawdown_from_high_90d"] = close / rolling_max_90 - 1.0
    data["volume_z_20d"] = (data["volume"] - volume_mean) / volume_std.replace(0, np.nan)
    data["range_pct"] = (high - low) / close
    columns = [
        "close",
        "ret_1d",
        "ret_20d",
        "ret_60d",
        "vol_20d",
        "atr_14d_pct",
        "ma_20d",
        "ma_60d",
        "ma_60d_dist",
        "price_percentile_90d",
        "drawdown_from_high_90d",
        "volume_z_20d",
        "range_pct",
    ]
    return data[columns]


def load_price_features(ohlcv_dir: Path | None, benchmark_path: Path | None) -> tuple[dict[str, pd.DataFrame], pd.DataFrame | None]:
    features: dict[str, pd.DataFrame] = {}
    if ohlcv_dir and ohlcv_dir.exists():
        for path in sorted(ohlcv_dir.glob("*.csv")):
            symbol = path.stem.replace("_", "-").upper()
            try:
                raw = pd.read_csv(path, encoding="utf-8-sig")
                features[symbol] = _price_features(raw)
            except Exception:  # noqa: BLE001 - 单个坏文件不应中断整体分析
                continue
    benchmark = None
    if benchmark_path and benchmark_path.exists():
        raw = pd.read_csv(benchmark_path, encoding="utf-8-sig")
        value_column = next((c for c in raw.columns if c not in {"timestamp", "date", "time"}), None)
        if value_column is not None:
            benchmark = _price_features(
                pd.DataFrame(
                    {
                        "timestamp": raw[next(c for c in raw.columns if c in {"timestamp", "date", "time"})],
                        "close": raw[value_column],
                    }
                ).assign(open=raw[value_column], high=raw[value_column], low=raw[value_column], volume=np.nan)
            )
    return features, benchmark


def add_market_features(
    trades: pd.DataFrame,
    ohlcv_dir: Path | None,
    benchmark_path: Path | None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    features, benchmark = load_price_features(ohlcv_dir, benchmark_path)
    data = trades.copy()
    pieces: list[pd.DataFrame] = []
    for symbol, group in data.groupby("symbol", sort=False):
        left = group.sort_values("entry_date")
        price = features.get(_normalize_symbol(symbol))
        if price is not None and not price.empty:
            renamed = price.reset_index().rename(columns={"date": "entry_date"})
            renamed = renamed.add_prefix("mkt_").rename(columns={"mkt_entry_date": "entry_date"})
            merged = pd.merge_asof(
                left,
                renamed,
                on="entry_date",
                direction="backward",
                allow_exact_matches=False,
            )
        else:
            merged = left.copy()
        pieces.append(merged)

    data = pd.concat(pieces, ignore_index=True) if pieces else data
    if benchmark is not None and not benchmark.empty:
        renamed = benchmark.reset_index().rename(columns={"date": "entry_date"})
        renamed = renamed.add_prefix("bench_").rename(columns={"bench_entry_date": "entry_date"})
        data = pd.merge_asof(
            data.sort_values("entry_date"),
            renamed,
            on="entry_date",
            direction="backward",
            allow_exact_matches=False,
        )

    trend_column = "mkt_ma_60d_dist" if "mkt_ma_60d_dist" in data.columns else "bench_ma_60d_dist"
    if trend_column in data.columns:
        data["market_regime"] = np.select(
            [data[trend_column] > 0.05, data[trend_column] < -0.05],
            ["bull", "bear"],
            default="range",
        )
    else:
        data["market_regime"] = "unknown"

    vol_column = "mkt_vol_20d" if "mkt_vol_20d" in data.columns else "bench_vol_20d"
    if vol_column in data.columns and data[vol_column].notna().sum() >= 10:
        try:
            data["vol_regime"] = pd.qcut(
                data[vol_column], q=3, labels=["low_vol", "mid_vol", "high_vol"], duplicates="drop"
            )
        except ValueError:
            data["vol_regime"] = "unknown"
    else:
        data["vol_regime"] = "unknown"

    coverage = {
        "symbols_with_ohlcv": len(features),
        "trades_with_symbol_features": int(data.get("mkt_vol_20d", pd.Series(dtype=float)).notna().sum()),
        "trades_with_benchmark_features": int(data.get("bench_vol_20d", pd.Series(dtype=float)).notna().sum()),
        "total_trades": int(len(data)),
        "benchmark_available": benchmark is not None,
    }
    return data, coverage


def summarize_feature_quintiles(data: pd.DataFrame, feature: str, label: str) -> pd.DataFrame:
    if feature not in data.columns:
        return pd.DataFrame()
    subset = data.loc[~data["is_dust"] & data[feature].notna()].copy()
    if len(subset) < 10:
        return pd.DataFrame()
    try:
        # rank(method="first") 先打破大量重复值（如价格分位 0/1），保证稳定得到 5 组。
        ranked = subset[feature].rank(method="first")
        subset["bucket"] = pd.qcut(ranked, q=5, labels=["Q1", "Q2", "Q3", "Q4", "Q5"])
    except ValueError:
        return pd.DataFrame()
    summary = summarize_groups(subset, by="bucket", min_trades=1)
    ranges = (
        subset.groupby("bucket", observed=True)[feature]
        .agg(["min", "max", "median"])
        .reset_index()
        .rename(columns={"min": "bucket_min", "max": "bucket_max", "median": "bucket_median"})
    )
    summary = summary.merge(ranges, on="bucket", how="left")
    summary["bucket"] = pd.Categorical(summary["bucket"], categories=["Q1", "Q2", "Q3", "Q4", "Q5"], ordered=True)
    summary = summary.sort_values("bucket").reset_index(drop=True)
    summary.insert(0, "feature", label)
    return summary


# ---------------------------------------------------------------------------
# 执行成本
# ---------------------------------------------------------------------------


def summarize_costs(fills: pd.DataFrame, by: str | list[str], *, min_fills: int = 1) -> pd.DataFrame:
    data = fills.dropna(subset=["slip_bps", "notional"]).copy()
    data = data.loc[data["notional"] > 0]
    keys = [by] if isinstance(by, str) else by

    def aggregate(group: pd.DataFrame) -> pd.Series:
        weights = group["notional"].to_numpy()
        slip = group["slip_bps"].to_numpy()
        commission = group["commission_bps"].to_numpy()
        total = group["total_cost_bps"].to_numpy()
        result = {
            "fills": int(len(group)),
            "turnover": float(weights.sum()),
            "avg_notional": float(weights.mean()),
            "mean_slip_bps": float(np.mean(slip)),
            "weighted_slip_bps": float(np.average(slip, weights=weights)) if weights.sum() else np.nan,
            "median_slip_bps": float(np.median(slip)),
            "p95_slip_bps": float(np.quantile(slip, 0.95)),
            "total_slip_usd": float((group["slip_unit"] * group["qty"]).sum()),
            "mean_commission_bps": float(np.mean(commission)),
            "weighted_commission_bps": float(np.average(commission, weights=weights)),
            "total_commission_usd": float(group["commission"].sum()),
            "mean_total_cost_bps": float(np.mean(total)),
            "weighted_total_cost_bps": float(np.average(total, weights=weights)),
        }
        for optional in [
            "spread_bps",
            "volatility_slippage_rate",
            "impact_slippage_rate",
            "participation_rate",
        ]:
            if optional in group.columns:
                values = group[optional].astype(float)
                if optional.endswith("_rate"):
                    values = values * 1e4
                result[f"mean_{optional}"] = float(values.mean())
        return pd.Series(result)

    summary = data.groupby(keys, dropna=False).apply(aggregate, include_groups=False).reset_index()
    summary = summary.loc[summary["fills"] >= min_fills]
    return summary.sort_values(keys if isinstance(keys, list) else [keys]).reset_index(drop=True)


def execution_cost_diagnostics(fills: pd.DataFrame) -> dict[str, Any]:
    data = fills.dropna(subset=["slip_bps", "notional"]).copy()
    data = data.loc[data["notional"] > 0]
    if data.empty:
        return {"fills": 0}
    weights = data["notional"].to_numpy()
    diagnostics = {
        "fills": int(len(data)),
        "turnover": float(weights.sum()),
        "mean_slip_bps": float(data["slip_bps"].mean()),
        "weighted_slip_bps": float(np.average(data["slip_bps"], weights=weights)),
        "median_slip_bps": float(data["slip_bps"].median()),
        "slip_std_bps": float(data["slip_bps"].std(ddof=1)) if len(data) > 1 else 0.0,
        "mean_commission_bps": float(data["commission_bps"].mean()),
        "weighted_commission_bps": float(np.average(data["commission_bps"], weights=weights)),
        "total_cost_usd": float((data["slip_unit"] * data["qty"]).sum() + data["commission"].sum()),
        "total_slip_usd": float((data["slip_unit"] * data["qty"]).sum()),
        "total_commission_usd": float(data["commission"].sum()),
        "has_intraday_time": bool(((data["hour"] != 0) | (data["minute"] != 0)).any()),
    }
    for optional in ["spread_bps", "volatility_slippage_rate", "impact_slippage_rate", "participation_rate"]:
        if optional in data.columns:
            values = data[optional].astype(float)
            if optional.endswith("_rate"):
                values = values * 1e4
            diagnostics[f"mean_{optional}"] = float(values.mean())

    correlations: dict[str, Any] = {}
    targets = {
        "notional": data["notional"],
        "participation_rate": data.get("participation_rate"),
    }
    for name, values in targets.items():
        if values is None:
            continue
        clean = pd.DataFrame({"x": values, "y": data["slip_bps"]}).dropna()
        if len(clean) >= 5:
            correlations[name] = {
                "pearson": float(clean["x"].corr(clean["y"], method="pearson")),
                "spearman": float(clean["x"].rank().corr(clean["y"].rank())),
                "n": int(len(clean)),
            }
    diagnostics["correlations"] = correlations
    return diagnostics


# ---------------------------------------------------------------------------
# 图表
# ---------------------------------------------------------------------------


def _setup_style() -> None:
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


def _save(fig: plt.Figure, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(path, bbox_inches="tight")
    plt.close(fig)


def _clip_series(series: pd.Series, lower: float = 0.01, upper: float = 0.99) -> pd.Series:
    clean = series.replace([np.inf, -np.inf], np.nan).dropna()
    if clean.empty:
        return clean
    return clean.clip(clean.quantile(lower), clean.quantile(upper))


def _chart_equity(
    out_dir: Path, label: str, equity: pd.Series, drawdown: pd.Series, benchmark_series: pd.Series | None
) -> str:
    """1) 权益曲线 + 回撤。"""
    fig, axes = plt.subplots(2, 1, figsize=(11, 6.4), sharex=True, gridspec_kw={"height_ratios": [2, 1]})
    axes[0].plot(equity.index, equity.values, color="#1f77b4", linewidth=1.2, label="Strategy equity")
    if benchmark_series is not None and not benchmark_series.empty:
        bench = benchmark_series.reindex(equity.index).ffill()
        bench = bench / bench.dropna().iloc[0] * equity.iloc[0]
        axes[0].plot(bench.index, bench.values, color="#999999", linewidth=0.9, alpha=0.8, label="Benchmark (normalized)")
    axes[0].set_ylabel("Equity (log scale)" if benchmark_series is not None and not benchmark_series.empty else "Equity")
    if benchmark_series is not None and not benchmark_series.empty:
        axes[0].set_yscale("log")
    axes[0].set_title(f"{label} — equity curve")
    axes[0].legend(loc="upper left")
    axes[1].fill_between(drawdown.index, drawdown.values * 100, 0, color="#d62728", alpha=0.35)
    axes[1].plot(drawdown.index, drawdown.values * 100, color="#d62728", linewidth=0.7)
    axes[1].set_ylabel("Drawdown (%)")
    axes[1].set_xlabel("Date")
    axes[1].set_title("Underwater curve")
    _save(fig, out_dir / "01_equity_and_drawdown.png")
    return "01_equity_and_drawdown.png"


def _chart_monthly_returns(out_dir: Path, monthly: pd.Series, yearly: pd.Series) -> str:
    """2) 月度收益热力图 + 年度收益。"""
    table = pd.DataFrame({"year": monthly.index.year, "month": monthly.index.month, "ret": monthly.values})
    pivot = table.pivot_table(index="year", columns="month", values="ret", aggfunc="first").sort_index()
    pivot = pivot.reindex(columns=range(1, 13))
    fig, axes = plt.subplots(1, 2, figsize=(13, max(3.4, 0.36 * len(pivot) + 1.6)), gridspec_kw={"width_ratios": [3.4, 1]})
    image = axes[0].imshow(pivot.values * 100, aspect="auto", cmap="RdYlGn", vmin=-10, vmax=10)
    axes[0].set_xticks(range(12), [str(i) for i in range(1, 13)])
    axes[0].set_yticks(range(len(pivot.index)), [str(y) for y in pivot.index])
    axes[0].set_title("Monthly returns (%)")
    for row in range(pivot.shape[0]):
        for col in range(pivot.shape[1]):
            value = pivot.values[row, col]
            if pd.notna(value):
                axes[0].text(col, row, f"{value * 100:.1f}", ha="center", va="center", fontsize=7)
    fig.colorbar(image, ax=axes[0], fraction=0.025, pad=0.02)
    colors = ["#2ca02c" if value >= 0 else "#d62728" for value in yearly.values]
    year_labels = [str(pd.Timestamp(y).year) for y in yearly.index]
    axes[1].bar(year_labels, yearly.values * 100, color=colors, alpha=0.85)
    axes[1].axhline(0, color="black", linewidth=0.6)
    axes[1].set_title("Annual returns (%)")
    axes[1].tick_params(axis="x", rotation=45)
    _save(fig, out_dir / "02_monthly_returns.png")
    return "02_monthly_returns.png"


def _chart_trade_distributions(out_dir: Path, data: pd.DataFrame) -> str:
    """3) 逐笔收益 / 持仓时间 / 策略分布。"""
    fig, axes = plt.subplots(1, 3, figsize=(13, 3.8))
    returns = _clip_series(data["net_return"], 0.01, 0.99)
    axes[0].hist(returns * 100, bins=40, color="#1f77b4", alpha=0.75)
    axes[0].axvline(0, color="black", linewidth=0.8)
    axes[0].set_title("Net return per trade (%)")
    axes[0].set_xlabel("Net return (%)")
    axes[0].set_ylabel("Trades")

    holding = data["holding_days"].clip(lower=0.04)
    bins = np.logspace(np.log10(max(holding.min(), 0.04)), np.log10(max(holding.max(), 1)), 35)
    axes[1].hist(holding, bins=bins, color="#ff7f0e", alpha=0.75)
    axes[1].set_xscale("log")
    axes[1].set_title("Holding period (days, log scale)")
    axes[1].set_xlabel("Days")

    top_strategies = data["entry_strategy"].value_counts().head(6).index
    plot_data = [data.loc[data["entry_strategy"] == name, "net_pnl"].values for name in top_strategies]
    axes[2].boxplot(plot_data, tick_labels=list(top_strategies), showfliers=False)
    axes[2].axhline(0, color="black", linewidth=0.8)
    axes[2].set_title("Net PnL by entry strategy")
    axes[2].set_ylabel("Net PnL")
    axes[2].tick_params(axis="x", rotation=25)
    _save(fig, out_dir / "03_trade_distributions.png")
    return "03_trade_distributions.png"


def _chart_attribution(out_dir: Path, data: pd.DataFrame) -> str:
    """4) 策略 / 品种归因。"""
    strategy_summary = summarize_groups(data, "entry_strategy")
    symbol_summary = summarize_groups(data, "symbol")
    fig, axes = plt.subplots(1, 2, figsize=(13, max(3.8, 0.35 * max(len(strategy_summary), len(symbol_summary)))))
    strategy_plot = strategy_summary.sort_values("net_pnl")
    colors = ["#2ca02c" if value >= 0 else "#d62728" for value in strategy_plot["net_pnl"]]
    axes[0].barh(strategy_plot["entry_strategy"], strategy_plot["net_pnl"], color=colors, alpha=0.85)
    axes[0].axvline(0, color="black", linewidth=0.7)
    axes[0].set_title("Net PnL by strategy")
    axes[0].set_xlabel("Net PnL")
    symbol_plot = symbol_summary.sort_values("net_pnl")
    colors = ["#2ca02c" if value >= 0 else "#d62728" for value in symbol_plot["net_pnl"]]
    axes[1].barh(symbol_plot["symbol"], symbol_plot["net_pnl"], color=colors, alpha=0.85)
    axes[1].axvline(0, color="black", linewidth=0.7)
    axes[1].set_title("Net PnL by symbol")
    axes[1].set_xlabel("Net PnL")
    _save(fig, out_dir / "04_attribution.png")
    return "04_attribution.png"


def _chart_time_series(out_dir: Path, data: pd.DataFrame) -> str:
    """5) 时间序列：交易活动 + 滚动指标（``data`` 需已按 exit_time 排序）。"""
    monthly_trades = data.set_index("exit_time").resample("ME").agg(
        trades=("net_pnl", "size"), net_pnl=("net_pnl", "sum")
    )
    rolling_win = (data["net_pnl"] > 0).rolling(60, min_periods=20).mean()
    rolling_pf = data["net_pnl"].rolling(60, min_periods=20).apply(_profit_factor, raw=False)
    fig, axes = plt.subplots(3, 1, figsize=(11, 8), sharex=False)
    axes[0].bar(monthly_trades.index, monthly_trades["trades"], width=24, color="#1f77b4", alpha=0.75)
    axes[0].set_title("Trades closed per month")
    axes[0].set_ylabel("Trades")
    axes[1].bar(monthly_trades.index, monthly_trades["net_pnl"], width=24, color="#2ca02c", alpha=0.75)
    axes[1].bar(
        monthly_trades.index[monthly_trades["net_pnl"] < 0],
        monthly_trades.loc[monthly_trades["net_pnl"] < 0, "net_pnl"],
        width=24,
        color="#d62728",
        alpha=0.75,
    )
    axes[1].axhline(0, color="black", linewidth=0.6)
    axes[1].set_title("Monthly net PnL")
    axes[1].set_ylabel("Net PnL")
    ax2 = axes[2]
    ax2.plot(data["exit_time"], rolling_win * 100, color="#1f77b4", label="Rolling 60-trade win rate (%)")
    ax2.set_ylabel("Win rate (%)", color="#1f77b4")
    ax2.tick_params(axis="y", labelcolor="#1f77b4")
    ax3 = ax2.twinx()
    pf_values = rolling_pf.replace([np.inf, -np.inf], np.nan).clip(0, 5)
    ax3.plot(data["exit_time"], pf_values, color="#ff7f0e", label="Rolling 60-trade profit factor")
    ax3.set_ylabel("Profit factor", color="#ff7f0e")
    ax3.tick_params(axis="y", labelcolor="#ff7f0e")
    ax2.set_title("Rolling trade-quality metrics")
    _save(fig, out_dir / "05_time_series.png")
    return "05_time_series.png"


def _chart_price_features(out_dir: Path, feature_summaries: dict[str, pd.DataFrame]) -> str | None:
    """6) 价格特征分组；没有可用特征时返回 ``None``。"""
    feature_keys = [key for key in ["vol_20d", "ma_60d_dist", "price_percentile_90d"] if key in feature_summaries]
    if not feature_keys:
        return None
    fig, axes = plt.subplots(1, len(feature_keys), figsize=(4.3 * len(feature_keys), 3.6))
    if len(feature_keys) == 1:
        axes = [axes]
    for axis, key in zip(axes, feature_keys):
        summary = feature_summaries[key]
        if summary.empty:
            axis.axis("off")
            continue
        x = np.arange(len(summary))
        axis.bar(x, summary["avg_net_return"] * 100, color="#1f77b4", alpha=0.75)
        axis.axhline(0, color="black", linewidth=0.6)
        axis.set_xticks(x, summary["bucket"].astype(str), rotation=0)
        axis.set_title(f"Avg net return by {key}")
        axis.set_ylabel("Avg net return (%)")
        twin = axis.twinx()
        twin.plot(x, summary["win_rate"] * 100, color="#ff7f0e", marker="o", linewidth=1)
        twin.set_ylabel("Win rate (%)", color="#ff7f0e")
        twin.set_ylim(0, 100)
    _save(fig, out_dir / "06_price_features.png")
    return "06_price_features.png"


def _chart_holding_vs_return(out_dir: Path, data: pd.DataFrame) -> str:
    """7) 持仓时间 vs 收益（``data`` 需已按 exit_time 排序，决定图例顺序）。"""
    fig, ax = plt.subplots(figsize=(7.4, 4.6))
    scatter = ax.scatter(
        data["holding_days"].clip(lower=0.04),
        _clip_series(data["net_return"], 0.01, 0.99) * 100,
        c=pd.factorize(data["entry_strategy"])[0],
        s=np.clip(data["entry_notional"] / max(data["entry_notional"].median(), 1) * 12, 4, 80),
        alpha=0.55,
        cmap="tab10",
    )
    ax.set_xscale("log")
    ax.axhline(0, color="black", linewidth=0.7)
    ax.set_xlabel("Holding period (days, log)")
    ax.set_ylabel("Net return (%)")
    ax.set_title("Holding period vs net return")
    handles, labels = scatter.legend_elements(prop="colors", num=min(6, data["entry_strategy"].nunique()))
    ax.legend(handles, [data["entry_strategy"].unique()[i] for i in range(len(handles))], loc="best", fontsize=7)
    _save(fig, out_dir / "07_holding_vs_return.png")
    return "07_holding_vs_return.png"


def _chart_execution_cost(out_dir: Path, cost_summaries: dict[str, pd.DataFrame], fills: pd.DataFrame) -> str:
    """8) 执行成本：按星期 / 月份 / 季度的平均滑点，以及名义金额 vs 滑点。"""
    weekdays = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"]
    fig, axes = plt.subplots(2, 2, figsize=(12, 7))
    weekday_summary = cost_summaries.get("weekday_name")
    if weekday_summary is not None and not weekday_summary.empty:
        ordered = weekday_summary.set_index("weekday_name").reindex(weekdays).dropna(subset=["mean_slip_bps"])
        axes[0, 0].bar(ordered.index, ordered["mean_slip_bps"], color="#1f77b4", alpha=0.8)
        axes[0, 0].set_title("Average slippage by weekday")
        axes[0, 0].set_ylabel("Slippage (bps)")
        axes[0, 0].tick_params(axis="x", rotation=30)
    month_summary = cost_summaries.get("month")
    if month_summary is not None and not month_summary.empty:
        axes[0, 1].bar(month_summary["month"].astype(int), month_summary["mean_slip_bps"], color="#ff7f0e", alpha=0.8)
        axes[0, 1].set_title("Average slippage by calendar month")
        axes[0, 1].set_xlabel("Month")
        axes[0, 1].set_ylabel("Slippage (bps)")
    quarter_summary = cost_summaries.get("quarter")
    if quarter_summary is not None and not quarter_summary.empty:
        axes[1, 0].bar(quarter_summary["quarter"].astype(str), quarter_summary["mean_slip_bps"], color="#2ca02c", alpha=0.8)
        axes[1, 0].set_title("Average slippage by quarter")
        axes[1, 0].set_ylabel("Slippage (bps)")
    cost_data = fills.dropna(subset=["slip_bps", "notional"])
    cost_data = cost_data.loc[cost_data["notional"] > 0]
    if not cost_data.empty:
        axes[1, 1].scatter(
            cost_data["notional"].clip(lower=1),
            cost_data["slip_bps"],
            s=10,
            alpha=0.4,
            color="#9467bd",
        )
        axes[1, 1].set_xscale("log")
        axes[1, 1].set_title("Fill notional vs slippage")
        axes[1, 1].set_xlabel("Notional (log)")
        axes[1, 1].set_ylabel("Slippage (bps)")
        if cost_data["slip_bps"].std(ddof=1) < 0.01:
            axes[1, 1].set_ylim(0, max(10.0, float(cost_data["slip_bps"].max()) * 1.5))
    _save(fig, out_dir / "08_execution_cost.png")
    return "08_execution_cost.png"


def make_charts(
    out_dir: Path,
    label: str,
    equity_frame: pd.DataFrame,
    account_series: dict[str, Any],
    benchmark_series: pd.Series | None,
    trades: pd.DataFrame,
    feature_summaries: dict[str, pd.DataFrame],
    cost_summaries: dict[str, pd.DataFrame],
    fills: pd.DataFrame,
) -> list[str]:
    _setup_style()
    out_dir.mkdir(parents=True, exist_ok=True)
    charts: list[str] = [
        _chart_equity(out_dir, label, account_series["equity"], account_series["drawdown"], benchmark_series)
    ]
    monthly = account_series["monthly_returns"]
    if len(monthly) > 1:
        charts.append(_chart_monthly_returns(out_dir, monthly, account_series["yearly_returns"]))

    data = trades.loc[~trades["is_dust"]].copy()
    if not data.empty:
        charts.append(_chart_trade_distributions(out_dir, data))
        charts.append(_chart_attribution(out_dir, data))
        data = data.sort_values("exit_time")
        charts.append(_chart_time_series(out_dir, data))
        feature_chart = _chart_price_features(out_dir, feature_summaries)
        if feature_chart is not None:
            charts.append(feature_chart)
        charts.append(_chart_holding_vs_return(out_dir, data))

    charts.append(_chart_execution_cost(out_dir, cost_summaries, fills))
    return charts


# ---------------------------------------------------------------------------
# 基准与横向对比
# ---------------------------------------------------------------------------


def load_benchmark(path: Path | None) -> pd.Series | None:
    if path is None or not path.exists():
        return None
    frame = pd.read_csv(path, encoding="utf-8-sig")
    time_column = next((c for c in ["timestamp", "date", "time"] if c in frame.columns), None)
    value_column = next((c for c in frame.columns if c not in {"timestamp", "date", "time"}), None)
    if time_column is None or value_column is None:
        return None
    timestamps = _normalize_time(frame[time_column])
    values = pd.to_numeric(frame[value_column], errors="coerce")
    series = pd.Series(values.to_numpy(), index=timestamps).dropna().sort_index()
    return series[series > 0]


def benchmark_diagnostics(equity: pd.Series, benchmark: pd.Series | None) -> dict[str, Any]:
    if benchmark is None or benchmark.empty:
        return {"available": False}
    aligned_bench = benchmark.reindex(equity.index).ffill().dropna()
    aligned_equity = equity.reindex(aligned_bench.index)
    if len(aligned_bench) < 2:
        return {"available": False}
    strategy_returns = aligned_equity.pct_change().dropna()
    benchmark_returns = aligned_bench.pct_change().dropna()
    joined = pd.concat([strategy_returns, benchmark_returns], axis=1).dropna()
    correlation = float(joined.corr().iloc[0, 1]) if len(joined) > 2 else np.nan
    return {
        "available": True,
        "benchmark_total_return": float(aligned_bench.iloc[-1] / aligned_bench.iloc[0] - 1.0),
        "strategy_total_return": float(aligned_equity.iloc[-1] / aligned_equity.iloc[0] - 1.0),
        "excess_return": float(
            aligned_equity.iloc[-1] / aligned_equity.iloc[0] - aligned_bench.iloc[-1] / aligned_bench.iloc[0]
        ),
        "daily_return_correlation": correlation,
        "samples": int(len(joined)),
    }


def compare_archived_runs(root: Path, out_dir: Path, *, dust_notional: float = 1.0) -> pd.DataFrame:
    rows: list[dict[str, Any]] = []
    for run_dir in sorted(root.iterdir()):
        trades_path = run_dir / "trades.csv"
        equity_path = run_dir / "equity.csv"
        if not trades_path.exists() or not equity_path.exists():
            continue
        try:
            fills, _ = load_fills(trades_path)
            trades, fifo = reconstruct_fifo(fills, dust_notional=dust_notional)
            equity_frame = load_equity(equity_path)
            account, _ = compute_account_metrics(equity_frame)
            trade_metrics = compute_trade_metrics(trades)
            rows.append(
                {
                    "run": run_dir.name,
                    "start": account["start"],
                    "end": account["end"],
                    "initial_capital": account["start_equity"],
                    "end_equity": account["end_equity"],
                    "trades": trade_metrics.get("trades", 0),
                    "total_return": account["total_return"],
                    "cagr": account["cagr"],
                    "sharpe": account["sharpe"],
                    "max_drawdown": account["max_drawdown"],
                    "profit_factor": trade_metrics.get("profit_factor"),
                    "win_rate": trade_metrics.get("win_rate"),
                    "avg_holding_days": trade_metrics.get("avg_holding_days"),
                    "net_pnl": trade_metrics.get("net_pnl"),
                    "total_commission": trade_metrics.get("total_commission"),
                    "total_slippage": trade_metrics.get("total_slippage"),
                }
            )
        except Exception as exc:  # noqa: BLE001 - 单个 run 失败不应中断对比
            rows.append({"run": run_dir.name, "error": str(exc)})
    frame = pd.DataFrame(rows)
    if frame.empty:
        return frame
    out_dir.mkdir(parents=True, exist_ok=True)
    frame.to_csv(out_dir / "runs_comparison.csv", index=False, encoding="utf-8-sig")

    valid = frame.dropna(subset=["total_return", "sharpe", "max_drawdown"])
    if len(valid) >= 2:
        _setup_style()
        fig, axes = plt.subplots(2, 2, figsize=(12, 7))

        def short_label(name: str) -> str:
            parts = str(name).split("_")
            code = parts[1][:6] if len(parts) > 1 else str(name)[:6]
            period = parts[2] if len(parts) > 2 else ""
            symbols = parts[3].replace("Syms", "") + "S" if len(parts) > 3 else ""
            ret = parts[4].replace("Ret", "") if len(parts) > 4 else ""
            return f"{code} {period} {symbols} {ret}".strip()

        labels = [short_label(name) for name in valid["run"]]
        color_return = ["#2ca02c" if value >= 0 else "#d62728" for value in valid["total_return"]]
        axes[0, 0].bar(labels, valid["total_return"] * 100, color=color_return, alpha=0.85)
        axes[0, 0].set_title("Total return (%)")
        axes[0, 1].bar(labels, valid["sharpe"], color="#1f77b4", alpha=0.85)
        axes[0, 1].set_title("Sharpe ratio")
        axes[1, 0].bar(labels, valid["max_drawdown"] * 100, color="#d62728", alpha=0.85)
        axes[1, 0].set_title("Max drawdown (%)")
        finite_pf = valid["profit_factor"].replace([np.inf, -np.inf], np.nan)
        axes[1, 1].bar(labels, finite_pf, color="#ff7f0e", alpha=0.85)
        axes[1, 1].set_title("Profit factor")
        for axis in axes.ravel():
            axis.tick_params(axis="x", rotation=30, labelsize=7)
        _save(fig, out_dir / "09_run_comparison.png")
    return frame


# ---------------------------------------------------------------------------
# 报告渲染
# ---------------------------------------------------------------------------


def _format_table(frame: pd.DataFrame, columns: list[tuple[str, str, str]]) -> pd.DataFrame:
    if frame is None or frame.empty:
        return pd.DataFrame()
    output = pd.DataFrame()
    for source, display, kind in columns:
        if source not in frame.columns:
            continue
        values = frame[source]
        if kind == "int":
            output[display] = values.map(lambda v: f"{int(v):,}" if pd.notna(v) else "—")
        elif kind == "money":
            output[display] = values.map(lambda v: _fmt_money(v, 2))
        elif kind == "money0":
            output[display] = values.map(lambda v: _fmt_money(v, 0))
        elif kind == "pct":
            output[display] = values.map(lambda v: _fmt_pct(v, 2))
        elif kind == "num":
            output[display] = values.map(lambda v: _fmt_num(v, 2))
        elif kind == "num4":
            output[display] = values.map(lambda v: _fmt_num(v, 4))
        elif kind == "days":
            output[display] = values.map(lambda v: f"{float(v):,.1f}" if pd.notna(v) else "—")
        elif kind == "text":
            output[display] = values.map(lambda v: "—" if pd.isna(v) else str(v))
        else:
            output[display] = values
    return output


def _kpi_table(account: dict[str, Any], trade_metrics: dict[str, Any]) -> pd.DataFrame:
    rows = [
        ("累计总收益", _fmt_pct(account.get("total_return"))),
        ("年化收益 (CAGR)", _fmt_pct(account.get("cagr"))),
        ("年化波动率", _fmt_pct(account.get("annualized_volatility"))),
        ("Sharpe Ratio", _fmt_num(account.get("sharpe"), 3)),
        ("Sortino Ratio", _fmt_num(account.get("sortino"), 3)),
        ("最大回撤 (MDD)", _fmt_pct(account.get("max_drawdown"))),
        ("Calmar Ratio", _fmt_num(account.get("calmar"), 3)),
        ("当前回撤", _fmt_pct(account.get("current_drawdown"))),
        ("水下时间占比", _fmt_pct(account.get("underwater_ratio"))),
        ("有效交易笔数", f"{trade_metrics.get('trades', 0):,}"),
        ("胜率", _fmt_pct(trade_metrics.get("win_rate"))),
        ("盈亏比 (Profit Factor)", _fmt_num(trade_metrics.get("profit_factor"), 3)),
        ("平均盈利", _fmt_money(trade_metrics.get("avg_win"))),
        ("平均亏损", _fmt_money(trade_metrics.get("avg_loss"))),
        ("期望值 / 笔", _fmt_money(trade_metrics.get("expectancy"))),
        ("净利润", _fmt_money(trade_metrics.get("net_pnl"))),
        ("手续费合计", _fmt_money(trade_metrics.get("total_commission"))),
        ("滑点合计", _fmt_money(trade_metrics.get("total_slippage"))),
        ("平均持仓时间", f"{_fmt_num(trade_metrics.get('avg_holding_days'), 1)} 天"),
        ("持仓时间中位数", f"{_fmt_num(trade_metrics.get('median_holding_days'), 1)} 天"),
        ("SQN", _fmt_num(trade_metrics.get("sqn"), 3)),
    ]
    return pd.DataFrame(rows, columns=["指标", "数值"])


def _report_summary(
    label: str,
    generated_at: str,
    trades_path: Path,
    equity_path: Path,
    benchmark_path: Path | None,
    out_dir: Path,
    account: dict[str, Any],
    trade_metrics: dict[str, Any],
    strategy_summary: pd.DataFrame,
    symbol_summary: pd.DataFrame,
    benchmark: dict[str, Any],
    add: Callable[[str], None],
) -> tuple[pd.Series | None, pd.Series | None]:
    add("# 交易历史日志：数据建模与绩效分析\n")
    add(f"- **数据集**：`{label}`")
    add(f"- **成交日志**：`{trades_path}`")
    add(f"- **权益曲线**：`{equity_path}`")
    add(f"- **基准**：`{benchmark_path}`" if benchmark_path else "- **基准**：未提供")
    add(f"- **生成时间**：{generated_at}")
    add(f"- **输出目录**：`{out_dir}`\n")

    add("## 1. 执行摘要\n")
    add("本报告把成交级日志重建为“成交明细 → FIFO 闭合交易 → 账户权益”的三层数据模型，"
        "并在此基础上分析交易行为、价格特征、时间序列、逐笔盈亏与执行成本。\n")
    best_strategy = strategy_summary.iloc[0] if not strategy_summary.empty else None
    worst_strategy = strategy_summary.iloc[-1] if not strategy_summary.empty else None
    top_symbol = symbol_summary.iloc[0] if not symbol_summary.empty else None
    add(f"- 账户累计收益 **{_fmt_pct(account.get('total_return'))}**，年化 **{_fmt_pct(account.get('cagr'))}**，"
        f"Sharpe **{_fmt_num(account.get('sharpe'), 3)}**，最大回撤 **{_fmt_pct(account.get('max_drawdown'))}**。")
    add(f"- 有效闭合交易 **{trade_metrics.get('trades', 0):,}** 笔，胜率 **{_fmt_pct(trade_metrics.get('win_rate'))}**，"
        f"Profit Factor **{_fmt_num(trade_metrics.get('profit_factor'), 3)}**，期望值 **{_fmt_money(trade_metrics.get('expectancy'))}**/笔。")
    add(f"- 平均持仓 **{_fmt_num(trade_metrics.get('avg_holding_days'), 1)} 天**，中位数 **{_fmt_num(trade_metrics.get('median_holding_days'), 1)} 天**；"
        f"手续费与滑点合计 **{_fmt_money((trade_metrics.get('total_commission') or 0) + (trade_metrics.get('total_slippage') or 0))}**。")
    if best_strategy is not None:
        add(f"- 贡献最大的策略是 **{best_strategy['entry_strategy']}**（净收益 {_fmt_money(best_strategy['net_pnl'])}，"
            f"胜率 {_fmt_pct(best_strategy['win_rate'])}）；表现最弱的是 **{worst_strategy['entry_strategy']}**"
            f"（净收益 {_fmt_money(worst_strategy['net_pnl'])}）。")
    if top_symbol is not None:
        add(f"- 贡献最大的品种是 **{top_symbol['symbol']}**（净收益 {_fmt_money(top_symbol['net_pnl'])}，"
            f"胜率 {_fmt_pct(top_symbol['win_rate'])}）。")
    if benchmark.get("available"):
        add(f"- 同期基准累计收益 **{_fmt_pct(benchmark.get('benchmark_total_return'))}**，"
            f"策略超额 **{_fmt_pct(benchmark.get('excess_return'))}**，日收益相关系数 **{_fmt_num(benchmark.get('daily_return_correlation'), 3)}**。")
    add("")

    add(_md_table(_kpi_table(account, trade_metrics)))
    add("")
    return best_strategy, worst_strategy


def _report_data_model(fill_diagnostics: dict[str, Any], fifo_diagnostics: dict[str, Any], add: Callable[[str], None]) -> None:
    add("## 2. 数据建模与质量\n")
    add("### 2.1 三层数据模型\n")
    add("```text\n"
        "raw fills (trades.csv)\n"
        "  └─ 清洗：校验 symbol/side/qty/price/commission，解析 theoretical_price 与滑点\n"
        "  └─ FIFO 配对：buy 平空/开多，sell 平多/开空，short 开空，cover 平空\n"
        "  └─ closed trades：每笔含 entry/exit、持仓时间、毛/净收益、手续费、滑点\n"
        "  └─ account：equity.csv 日频权益 → 收益、回撤、Sharpe、月度/年度收益\n"
        "```\n")
    add("成本口径说明：")
    add("- `gross_pnl_fill`：按实际成交价计算的价格收益，成交价中已包含滑点；")
    add("- `gross_pnl_reference`：按 `theoretical_price`（无滑点参考价）计算的毛收益；")
    add("- `net_pnl = gross_pnl_fill - commission`，与账户权益口径一致；")
    add("- 等价地，`net_pnl = gross_pnl_reference - commission - slippage`，因此“净收益”已经扣除了手续费与滑点。\n")

    field_dictionary = pd.DataFrame(
        [
            ("order_id", "订单/成交标识；部分成交可重复"),
            ("signal_time", "信号时间（日频日志通常只有日期）"),
            ("fill_time", "成交时间；本分析的时间轴与持仓时间基准"),
            ("symbol", "品种，统一为 BTC-USDT / BTC/USDT 形式"),
            ("side", "buy / sell / short / cover；分别对应开多/平多/开空/平空"),
            ("qty", "成交数量（base asset）"),
            ("fill_price", "实际成交价（已包含滑点）"),
            ("theoretical_price", "无滑点参考价；缺失时用 fill_price ∓ slip 反推"),
            ("commission", "手续费（quote currency）"),
            ("slip", "单位价格滑点；正值表示不利方向"),
            ("slip_dir", "滑点方向（positive / negative）"),
            ("strategy_id / strategy", "策略归属"),
            ("exit_reason", "退出原因（信号/止损/风控/状态切换等）"),
            ("is_maker", "是否 maker 成交（若日志提供）"),
        ],
        columns=["字段", "含义与建模处理"],
    )
    add("### 2.2 字段字典\n")
    add(_md_table(field_dictionary))
    add("")

    quality_rows = [
        ("成交记录数", f"{fill_diagnostics.get('rows', 0):,}"),
        ("有效成交数", f"{fill_diagnostics.get('valid_fills', 0):,}"),
        ("无效成交数", f"{fill_diagnostics.get('invalid_fills', 0):,}"),
        ("唯一订单数", f"{fill_diagnostics.get('unique_orders', 0):,}"),
        ("品种数", f"{fill_diagnostics.get('symbols', 0):,}"),
        ("策略数", f"{len(fill_diagnostics.get('strategies', [])):,}"),
        ("时间范围", f"{fill_diagnostics.get('start')} → {fill_diagnostics.get('end')}"),
        ("成交方向分布", json.dumps(fill_diagnostics.get("sides", {}), ensure_ascii=False)),
        ("闭合交易数（FIFO）", f"{fifo_diagnostics.get('closed_trades', 0):,}"),
        ("有效交易数（剔除 dust）", f"{fifo_diagnostics.get('economically_meaningful_trades', 0):,}"),
        ("dust / 残差交易", f"{fifo_diagnostics.get('dust_trades', 0):,}"),
        ("未平仓 lot 数", f"{fifo_diagnostics.get('open_lots', 0):,}"),
        ("未平仓名义金额", _fmt_money(fifo_diagnostics.get("open_lot_notional"))),
        ("FIFO 毛收益（成交价）", _fmt_money(fifo_diagnostics.get("gross_pnl_fill"))),
        ("FIFO 毛收益（参考价）", _fmt_money(fifo_diagnostics.get("gross_pnl_reference"))),
        ("FIFO 手续费", _fmt_money(fifo_diagnostics.get("commission"))),
        ("FIFO 滑点", _fmt_money(fifo_diagnostics.get("slippage"))),
        ("FIFO 净收益", _fmt_money(fifo_diagnostics.get("net_pnl"))),
    ]
    add(_md_table(pd.DataFrame(quality_rows, columns=["检查项", "结果"])))
    add("")
    if fifo_diagnostics.get("dust_trades", 0):
        add(f"> 口径说明：项目原始 `report.txt` 的交易计数通常包含全部 FIFO lot（{fifo_diagnostics.get('closed_trades', 0)} 笔）；"
            f"其中 {fifo_diagnostics.get('dust_trades', 0)} 笔为浮点残差/极小名义金额（< dust 阈值），"
            f"本报告在胜率、PF、逐笔收益等统计中剔除，得到 {fifo_diagnostics.get('economically_meaningful_trades', 0)} 笔有效交易。"
            "由于 dust 的净收益接近 0，累计净收益与原始报告仍然一致。\n")
    if fill_diagnostics.get("invalid_reasons"):
        add("无效记录示例：")
        add("```text\n" + "\n".join(fill_diagnostics["invalid_reasons"][:20]) + "\n```\n")


def _report_behavior(
    trade_metrics: dict[str, Any],
    strategy_summary: pd.DataFrame,
    symbol_summary: pd.DataFrame,
    exit_summary: pd.DataFrame,
    holding_summary: pd.DataFrame,
    add: Callable[[str], None],
) -> None:
    add("## 3. 交易行为特征\n")
    behavior_rows = [
        ("交易笔数", f"{trade_metrics.get('trades', 0):,}"),
        ("多头笔数 / 空头笔数", f"{trade_metrics.get('long_trades', 0):,} / {trade_metrics.get('short_trades', 0):,}"),
        ("多头净收益 / 空头净收益", f"{_fmt_money(trade_metrics.get('long_net_pnl'))} / {_fmt_money(trade_metrics.get('short_net_pnl'))}"),
        ("多头胜率 / 空头胜率", f"{_fmt_pct(trade_metrics.get('long_win_rate'))} / {_fmt_pct(trade_metrics.get('short_win_rate'))}"),
        ("平均持仓（天）", _fmt_num(trade_metrics.get("avg_holding_days"), 1)),
        ("持仓中位数（天）", _fmt_num(trade_metrics.get("median_holding_days"), 1)),
        ("持仓 P90（天）", _fmt_num(trade_metrics.get("p90_holding_days"), 1)),
        ("最长持仓（天）", _fmt_num(trade_metrics.get("max_holding_days"), 1)),
        ("单笔最大盈利", _fmt_money(trade_metrics.get("best_trade"))),
        ("单笔最大亏损", _fmt_money(trade_metrics.get("worst_trade"))),
        ("最大连续盈利 / 亏损", f"{trade_metrics.get('max_consecutive_wins', 0)} / {trade_metrics.get('max_consecutive_losses', 0)}"),
        ("前 10% 盈利交易的利润占比", _fmt_pct(trade_metrics.get("top10pct_profit_share"))),
        ("单笔平均成本（bps）", _fmt_num(trade_metrics.get("cost_bps_mean"), 2)),
    ]
    add(_md_table(pd.DataFrame(behavior_rows, columns=["行为指标", "数值"])))
    add("")

    add("### 3.1 按策略\n")
    strategy_table = _format_table(
        strategy_summary,
        [
            ("entry_strategy", "策略", "text"),
            ("trades", "笔数", "int"),
            ("win_rate", "胜率", "pct"),
            ("net_pnl", "净收益", "money"),
            ("profit_factor", "PF", "num"),
            ("avg_net_return", "平均净收益率", "pct"),
            ("median_net_return", "净收益率中位数", "pct"),
            ("avg_holding_days", "平均持仓(天)", "days"),
            ("share_of_net", "净收益占比", "pct"),
        ],
    )
    add(_md_table(strategy_table))
    add("")

    add("### 3.2 按品种\n")
    symbol_table = _format_table(
        symbol_summary,
        [
            ("symbol", "品种", "text"),
            ("trades", "笔数", "int"),
            ("win_rate", "胜率", "pct"),
            ("net_pnl", "净收益", "money"),
            ("profit_factor", "PF", "num"),
            ("avg_net_return", "平均净收益率", "pct"),
            ("avg_holding_days", "平均持仓(天)", "days"),
            ("share_of_net", "净收益占比", "pct"),
        ],
    )
    add(_md_table(symbol_table))
    add("")

    add("### 3.3 按退出原因与持仓区间\n")
    exit_table = _format_table(
        exit_summary,
        [
            ("exit_reason", "退出原因", "text"),
            ("trades", "笔数", "int"),
            ("win_rate", "胜率", "pct"),
            ("net_pnl", "净收益", "money"),
            ("profit_factor", "PF", "num"),
            ("avg_holding_days", "平均持仓(天)", "days"),
        ],
    )
    add(_md_table(exit_table, max_rows=15))
    add("")
    holding_table = _format_table(
        holding_summary,
        [
            ("holding_bucket", "持仓区间", "text"),
            ("trades", "笔数", "int"),
            ("win_rate", "胜率", "pct"),
            ("net_pnl", "净收益", "money"),
            ("profit_factor", "PF", "num"),
            ("avg_net_return", "平均净收益率", "pct"),
        ],
    )
    add(_md_table(holding_table))
    add("")


def _report_price_features(
    feature_coverage: dict[str, Any],
    feature_summaries: dict[str, pd.DataFrame],
    add: Callable[[str], None],
) -> None:
    add("## 4. 价格特征\n")
    add(f"价格特征使用 `data/binance/1d` 的日线 OHLCV，并按 entry_date 向后对齐（不使用当日收盘后的数据）。"
        f"覆盖情况：{feature_coverage.get('trades_with_symbol_features', 0)} / {feature_coverage.get('total_trades', 0)} 笔交易有品种级特征，"
        f"{feature_coverage.get('trades_with_benchmark_features', 0)} 笔有基准特征。\n")
    feature_defs = pd.DataFrame(
        [
            ("vol_20d", "入场前 20 日已实现波动率（年化）"),
            ("ma_60d_dist", "收盘价相对 60 日均线的偏离度"),
            ("price_percentile_90d", "收盘价在 90 日区间中的分位（0=区间低点，1=区间高点）"),
            ("drawdown_from_high_90d", "相对 90 日高点的回撤"),
            ("atr_14d_pct", "14 日 ATR / 收盘价"),
        ],
        columns=["特征", "定义"],
    )
    add(_md_table(feature_defs))
    add("")

    feature_labels = {
        "vol_20d": "波动率",
        "ma_60d_dist": "趋势偏离",
        "price_percentile_90d": "价格分位",
    }
    for key, label_text in feature_labels.items():
        summary = feature_summaries.get(key)
        if summary is None or summary.empty:
            continue
        table = _format_table(
            summary,
            [
                ("bucket", "分组", "text"),
                ("bucket_median", f"{label_text}中位数", "num4"),
                ("trades", "笔数", "int"),
                ("win_rate", "胜率", "pct"),
                ("avg_net_return", "平均净收益率", "pct"),
                ("net_pnl", "净收益", "money"),
                ("profit_factor", "PF", "num"),
            ],
        )
        add(f"### 4.{list(feature_labels).index(key) + 1} {label_text}分组\n")
        add(_md_table(table))
        add("")

    findings: list[str] = []
    for key, label_text in feature_labels.items():
        summary = feature_summaries.get(key)
        if summary is None or summary.empty or summary["avg_net_return"].notna().sum() == 0:
            continue
        best = summary.loc[summary["avg_net_return"].idxmax()]
        worst = summary.loc[summary["avg_net_return"].idxmin()]
        findings.append(
            f"- **{label_text}**：平均净收益率最高的是 {best['bucket']} 组"
            f"（{_fmt_pct(best['avg_net_return'])}，胜率 {_fmt_pct(best['win_rate'])}，{int(best['trades'])} 笔）；"
            f"最低的是 {worst['bucket']} 组（{_fmt_pct(worst['avg_net_return'])}，"
            f"胜率 {_fmt_pct(worst['win_rate'])}，{int(worst['trades'])} 笔）。"
        )
    if findings:
        add("### 4.4 价格特征小结\n")
        add("\n".join(findings))
        add("\n> 注：以上为单变量分组结果，可能混合了策略、品种与时间段差异；"
            "若要判断因果，需要在策略/品种内部分层后再比较。\n")


def _report_time_series(account: dict[str, Any], add: Callable[[str], None]) -> None:
    add("## 5. 时间序列分析\n")
    yearly_rows = []
    for year, value in account.get("yearly_returns", {}).items():
        yearly_rows.append((year, _fmt_pct(value)))
    add(_md_table(pd.DataFrame(yearly_rows, columns=["年份", "年度收益"])))
    add("")
    yearly_map = account.get("yearly_returns", {})
    if yearly_map:
        top_year, top_value = max(yearly_map.items(), key=lambda item: item[1])
        worst_year, worst_value = min(yearly_map.items(), key=lambda item: item[1])
        add(f"> 收益时间集中度：最高年度为 **{top_year}**（{_fmt_pct(top_value)}），"
            f"最低年度为 **{worst_year}**（{_fmt_pct(worst_value)}）。"
            "若收益高度集中于单一年份，需要检查是否依赖单一市场行情/参数选择。\n")
    drawdowns = account.get("drawdown_episodes")
    if isinstance(drawdowns, pd.DataFrame) and not drawdowns.empty:
        dd_table = drawdowns.copy()
        dd_table["peak"] = pd.to_datetime(dd_table["peak"]).dt.strftime("%Y-%m-%d")
        dd_table["trough"] = pd.to_datetime(dd_table["trough"]).dt.strftime("%Y-%m-%d")
        dd_table["recovery"] = pd.to_datetime(dd_table["recovery"]).dt.strftime("%Y-%m-%d")
        add("### 5.1 主要回撤区间\n")
        add(_md_table(
            _format_table(
                dd_table,
                [
                    ("peak", "峰值日", "text"),
                    ("trough", "谷底日", "text"),
                    ("recovery", "恢复日", "text"),
                    ("depth_pct", "回撤幅度", "pct"),
                    ("depth_amount", "回撤金额", "money"),
                    ("duration_days", "下跌天数", "int"),
                    ("recovery_days", "恢复天数", "int"),
                ],
            )
        ))
        add("")
    add("时间序列图包含：权益曲线与水下曲线（图 1）、月度收益热力图（图 2）、"
        "月度交易活动与滚动胜率/盈亏比（图 5）。\n")


def _report_fifo_trades(trades: pd.DataFrame, add: Callable[[str], None]) -> None:
    add("## 6. FIFO 配对与逐笔交易\n")
    add("FIFO 配对按 `symbol` 独立维护多头/空头队列：开仓 lot 进入队列，平仓成交按时间优先消耗最早 lot；"
        "部分成交会拆分为多笔闭合交易。每笔交易同时记录成交价口径与参考价口径，便于区分“价格收益”和“成本拖累”。\n")
    add("逐笔字段：`gross_return`（参考价口径，未扣成本）、`gross_return_fill`（成交价口径，已含滑点）、"
        "`slippage_return`、`commission_return`、`net_return`；满足 "
        "`net_return = gross_return - slippage_return - commission_return`。\n")
    sample_columns = [
        ("trade_id", "交易ID", "text"),
        ("symbol", "品种", "text"),
        ("direction", "方向", "text"),
        ("entry_strategy", "入场策略", "text"),
        ("entry_time", "入场时间", "text"),
        ("exit_time", "出场时间", "text"),
        ("holding_days", "持仓(天)", "days"),
        ("gross_return", "毛收益率", "pct"),
        ("net_return", "净收益率", "pct"),
        ("commission", "手续费", "money"),
        ("slippage", "滑点", "money"),
        ("net_pnl", "净收益", "money"),
    ]
    data = trades.loc[~trades["is_dust"]].copy()
    add("### 6.1 盈利最大的 10 笔\n")
    add(_md_table(_format_table(data.nlargest(10, "net_pnl"), sample_columns)))
    add("")
    add("### 6.2 亏损最大的 10 笔\n")
    add(_md_table(_format_table(data.nsmallest(10, "net_pnl"), sample_columns)))
    add("")
    add("完整逐笔明细见 `trades_fifo.csv`；成交明细见 `fills_clean.csv`。\n")


def _report_account(
    account: dict[str, Any],
    trade_metrics: dict[str, Any],
    benchmark: dict[str, Any],
    add: Callable[[str], None],
) -> None:
    add("## 7. 账户级核心绩效\n")
    add(_md_table(_kpi_table(account, trade_metrics)))
    add("")
    add("指标定义：")
    add("- **累计收益曲线**：`equity.csv` 的日频权益，按 `equity_t / equity_0 - 1` 计算；")
    add("- **胜率**：`net_pnl > 0` 的交易数 / 有效交易数；")
    add("- **盈亏比 (Profit Factor)**：总盈利 / 总亏损绝对值；")
    add("- **最大回撤 (MDD)**：`min(equity / cummax(equity) - 1)`；")
    add("- **Sharpe Ratio**：日收益均值 / 日收益标准差 × √365.25（无风险利率按 0）；")
    add("- **Sortino Ratio**：日收益均值 / 下行日收益标准差 × √365.25。\n")
    if benchmark.get("available"):
        add("### 7.1 基准对比\n")
        bench_table = pd.DataFrame(
            [
                ("策略累计收益", _fmt_pct(benchmark.get("strategy_total_return"))),
                ("基准累计收益", _fmt_pct(benchmark.get("benchmark_total_return"))),
                ("超额收益", _fmt_pct(benchmark.get("excess_return"))),
                ("日收益相关系数", _fmt_num(benchmark.get("daily_return_correlation"), 3)),
                ("对齐样本数", f"{benchmark.get('samples', 0):,}"),
            ],
            columns=["指标", "数值"],
        )
        add(_md_table(bench_table))
        add("> 注：基准为价格指数，未扣交易成本、滑点与风险预算，不能直接视为可交易替代品；"
            "其作用是对照市场 beta，而不是评价策略是否“应该”跑赢。\n")


def _report_cost_overview(
    cost_diagnostics: dict[str, Any],
    cost_summaries: dict[str, pd.DataFrame],
    add: Callable[[str], None],
) -> None:
    add("## 8. 执行成本与成交时段\n")
    add(f"共分析 **{cost_diagnostics.get('fills', 0):,}** 笔成交，成交名义金额 **{_fmt_money(cost_diagnostics.get('turnover'))}**；"
        f"平均滑点 **{_fmt_num(cost_diagnostics.get('mean_slip_bps'), 2)} bps**，"
        f"按名义金额加权 **{_fmt_num(cost_diagnostics.get('weighted_slip_bps'), 2)} bps**；"
        f"平均手续费 **{_fmt_num(cost_diagnostics.get('mean_commission_bps'), 2)} bps**。\n")
    cost_table = pd.DataFrame(
        [
            ("平均滑点 (bps)", _fmt_num(cost_diagnostics.get("mean_slip_bps"), 2)),
            ("加权平均滑点 (bps)", _fmt_num(cost_diagnostics.get("weighted_slip_bps"), 2)),
            ("滑点中位数 (bps)", _fmt_num(cost_diagnostics.get("median_slip_bps"), 2)),
            ("滑点标准差 (bps)", _fmt_num(cost_diagnostics.get("slip_std_bps"), 2)),
            ("平均手续费 (bps)", _fmt_num(cost_diagnostics.get("mean_commission_bps"), 2)),
            ("加权平均手续费 (bps)", _fmt_num(cost_diagnostics.get("weighted_commission_bps"), 2)),
            ("滑点总额", _fmt_money(cost_diagnostics.get("total_slip_usd"))),
            ("手续费总额", _fmt_money(cost_diagnostics.get("total_commission_usd"))),
            ("总执行成本", _fmt_money(cost_diagnostics.get("total_cost_usd"))),
            ("是否含小时级时间", "是" if cost_diagnostics.get("has_intraday_time") else "否（仅日期）"),
        ],
        columns=["成本指标", "数值"],
    )
    add(_md_table(cost_table))
    add("")
    if cost_diagnostics.get("has_intraday_time"):
        add("日志包含小时级时间，按 UTC 时段（Asia 00-08 / Europe 08-16 / US 16-24）统计。\n")
    else:
        add("> **时段口径限制**：本数据的 `fill_time` 仅到日粒度（00:00），无法还原真实小时级 session。"
            "因此下文以 **星期、月份、季度** 作为成交时段的代理变量；若后续日志包含小时，可自动切换为 UTC 时段统计。\n")

    for key, title in [("weekday_name", "按星期"), ("month", "按月份"), ("quarter", "按季度")]:
        summary = cost_summaries.get(key)
        if summary is None or summary.empty:
            continue
        table = _format_table(
            summary,
            [
                (key, "时段", "text"),
                ("fills", "成交数", "int"),
                ("turnover", "名义金额", "money0"),
                ("mean_slip_bps", "平均滑点(bps)", "num"),
                ("weighted_slip_bps", "加权滑点(bps)", "num"),
                ("median_slip_bps", "中位滑点(bps)", "num"),
                ("p95_slip_bps", "P95滑点(bps)", "num"),
                ("total_slip_usd", "滑点金额", "money"),
                ("mean_total_cost_bps", "平均总成本(bps)", "num"),
            ],
        )
        add(f"### 8.{['weekday_name', 'month', 'quarter'].index(key) + 1} {title}\n")
        add(_md_table(table))
        add("")


def _report_cost_drivers(
    fills: pd.DataFrame,
    cost_diagnostics: dict[str, Any],
    cost_summaries: dict[str, pd.DataFrame],
    add: Callable[[str], None],
) -> None:
    if "spread_bps" in fills.columns:
        add("### 8.4 成本分解（rich schema）\n")
        component_rows = []
        for key, label_text in [
            ("mean_spread_bps", "点差"),
            ("mean_volatility_slippage_rate", "波动滑点"),
            ("mean_impact_slippage_rate", "冲击成本"),
            ("mean_participation_rate", "平均参与率"),
        ]:
            if key in cost_diagnostics:
                value = cost_diagnostics[key]
                component_rows.append((label_text, _fmt_num(value, 3)))
        if component_rows:
            add(_md_table(pd.DataFrame(component_rows, columns=["成本分量", "均值(bps)"])))
            add("")
    correlation_stats = {
        name: stats
        for name, stats in (cost_diagnostics.get("correlations") or {}).items()
        if stats.get("pearson") is not None and math.isfinite(stats.get("pearson"))
    }
    if correlation_stats:
        rows = []
        for name, stats in correlation_stats.items():
            rows.append(
                (name, _fmt_num(stats.get("pearson"), 3), _fmt_num(stats.get("spearman"), 3), stats.get("n"))
            )
        add("### 8.5 滑点与规模/参与率的相关性\n")
        add(_md_table(pd.DataFrame(rows, columns=["变量", "Pearson", "Spearman", "样本数"])))
        add("")
        numeric = {
            name: stats.get("pearson")
            for name, stats in correlation_stats.items()
            if stats.get("pearson") is not None
        }
        if numeric:
            weakest = min(numeric.items(), key=lambda item: abs(item[1]))
            add(f"> 相关性整体较弱（|Pearson| 最大约 {_fmt_num(max(abs(v) for v in numeric.values()), 3)}）；"
                f"其中 {weakest[0]} 与滑点的线性关系最弱。"
                "这说明滑点更多由波动率、点差与订单执行时点决定，而非单纯的订单规模。\n")

    session_findings: list[str] = []
    for key, label_text in [("weekday_name", "星期"), ("month", "月份"), ("quarter", "季度")]:
        summary = cost_summaries.get(key)
        if summary is None or summary.empty or summary["mean_slip_bps"].notna().sum() < 2:
            continue
        valid = summary.dropna(subset=["mean_slip_bps"])
        high = valid.loc[valid["mean_slip_bps"].idxmax()]
        low = valid.loc[valid["mean_slip_bps"].idxmin()]
        delta = float(high["mean_slip_bps"] - low["mean_slip_bps"])
        if abs(delta) < 0.01:
            session_findings.append(
                f"- **{label_text}**：各分组平均滑点几乎完全相同（约 {_fmt_num(high['mean_slip_bps'], 2)} bps），"
                "符合固定滑点模型的特征。"
            )
        else:
            session_findings.append(
                f"- **{label_text}**：平均滑点最高为 {high[key]}（{_fmt_num(high['mean_slip_bps'], 2)} bps，"
                f"{int(high['fills'])} 笔），最低为 {low[key]}（{_fmt_num(low['mean_slip_bps'], 2)} bps，"
                f"{int(low['fills'])} 笔），差异 {_fmt_num(delta, 2)} bps。"
            )
    if session_findings:
        add("### 8.6 成交时段与成本结论\n")
        add("\n".join(session_findings))
        add("\n> 由于日志仅有日期，以上“时段”是星期/月份/季度代理，不能等同于日内 session；"
            "其差异可能混合了行情波动率、年份与品种结构变化。若需要真正的 session 结论，"
            "必须把 `fill_time` 补齐到小时/分钟并记录 quote/mid。\n")


def _report_findings(
    account: dict[str, Any],
    trade_metrics: dict[str, Any],
    strategy_summary: pd.DataFrame,
    cost_diagnostics: dict[str, Any],
    add: Callable[[str], None],
    best_strategy: pd.Series | None,
    worst_strategy: pd.Series | None,
) -> None:
    add("## 9. 结论与建议\n")
    add("### 9.1 主要发现\n")
    cagr_value = _safe_float(account.get("cagr")) or 0.0
    if cagr_value >= 0.10:
        return_tone = "收益水平较好"
    elif cagr_value >= 0.03:
        return_tone = "收益水平中等"
    else:
        return_tone = "收益水平偏低"
    recovery_days = account.get("max_drawdown_recovery_days")
    if recovery_days is None:
        recovery_tone = "最大回撤尚未恢复，当前仍处在回撤/修复区间。"
    elif recovery_days > 180:
        recovery_tone = f"最大回撤恢复耗时 {recovery_days} 天，资金曲线修复较慢。"
    else:
        recovery_tone = "最大回撤恢复时间在可接受范围内。"
    add(f"1. **收益与风险**：累计收益 {_fmt_pct(account.get('total_return'))}，最大回撤 {_fmt_pct(account.get('max_drawdown'))}，"
        f"Sharpe {_fmt_num(account.get('sharpe'), 3)}。{return_tone}；{recovery_tone}")
    pf_value = _safe_float(trade_metrics.get("profit_factor"))
    if pf_value is None:
        pf_tone = "PF 无法计算（缺少亏损样本）。"
    elif pf_value >= 2.0:
        pf_tone = "PF 较高，盈利交易的盈利幅度显著大于亏损；但仍需关注样本量与尾部风险。"
    elif pf_value >= 1.2:
        pf_tone = "PF 高于 1，但安全边际有限，成本与单笔尾部风险可能显著侵蚀优势。"
    elif pf_value >= 1.0:
        pf_tone = "PF 仅略高于 1，成本与亏损正在侵蚀策略优势。"
    else:
        pf_tone = "PF 低于 1，策略在扣除成本后整体亏损。"
    add(f"2. **交易质量**：胜率 {_fmt_pct(trade_metrics.get('win_rate'))}，PF {_fmt_num(trade_metrics.get('profit_factor'), 3)}，"
        f"期望值 {_fmt_money(trade_metrics.get('expectancy'))}/笔。{pf_tone}")
    add(f"3. **行为特征**：平均持仓 {_fmt_num(trade_metrics.get('avg_holding_days'), 1)} 天，"
        f"前 10% 盈利交易贡献了 {_fmt_pct(trade_metrics.get('top10pct_profit_share'))} 的正收益，"
        "呈现明显的右尾依赖；应重点控制连续亏损与单笔大亏。")
    if len(strategy_summary) > 1 and best_strategy is not None and worst_strategy is not None:
        add(f"4. **策略分化**：{best_strategy['entry_strategy']} 是主要利润来源，"
            f"而 {worst_strategy['entry_strategy']} 持续拖累；建议对弱策略做降权、暂停或重新参数化。")
    elif best_strategy is not None:
        add(f"4. **策略集中度**：样本仅包含 **{best_strategy['entry_strategy']}** 一个策略，"
            "无法做策略间横向比较；建议增加策略/参数对照组，检验收益是否来自单一市场环境。")
    add(f"5. **成本**：滑点合计 {_fmt_money(cost_diagnostics.get('total_slip_usd'))}，手续费合计 "
        f"{_fmt_money(cost_diagnostics.get('total_commission_usd'))}；"
        f"平均滑点 {_fmt_num(cost_diagnostics.get('mean_slip_bps'), 2)} bps。"
        + (
            "该日志滑点为固定模型，成本对时段的敏感性主要来自成交量与名义金额，而非滑点率本身。"
            if cost_diagnostics.get("slip_std_bps", 1.0) < 0.01
            else "滑点随时段/波动/参与率变化，建议按高成本时段优化执行。"
        ))
    add("")


def _report_recommendations(add: Callable[[str], None]) -> None:
    add("### 9.2 建议\n")
    add("- **数据层**：把成交时间补齐到秒/毫秒，并记录真实 mid/quote、成交方向、participation rate；"
        "否则无法可靠评估小时级 session、点差与冲击成本。")
    add("- **策略层**：对利润高度集中的策略/品种设置暴露上限，避免单一趋势行情决定全年收益；"
        "对弱策略建立自动降权/停机规则。")
    add("- **执行层**：按名义金额分档统计滑点，优先优化大单；对高波动时段使用限价/分批执行，"
        "并把手续费与滑点纳入策略准入阈值。")
    add("- **风控层**：以 MDD、滚动 Sharpe、连续亏损笔数为触发器，结合回撤预算动态缩放仓位。")
    add("")


def _report_appendix(
    label: str,
    trades_path: Path,
    equity_path: Path,
    benchmark_path: Path | None,
    out_dir: Path,
    charts: list[str],
    comparison: pd.DataFrame | None,
    warnings: list[str],
    add: Callable[[str], None],
) -> None:
    if comparison is not None and not comparison.empty:
        add("## 10. 多组回测横向对比\n")
        comp_table = _format_table(
            comparison,
            [
                ("run", "运行", "text"),
                ("trades", "笔数", "int"),
                ("total_return", "累计收益", "pct"),
                ("cagr", "CAGR", "pct"),
                ("sharpe", "Sharpe", "num"),
                ("max_drawdown", "MDD", "pct"),
                ("profit_factor", "PF", "num"),
                ("win_rate", "胜率", "pct"),
                ("avg_holding_days", "平均持仓(天)", "days"),
            ],
        )
        add(_md_table(comp_table))
        add("")

    appendix_no = 11 if comparison is not None and not comparison.empty else 10
    add(f"## {appendix_no}. 附录\n")
    add(f"### {appendix_no}.1 输出文件\n")
    add("```text\n"
        + "\n".join(
            [
                "fills_clean.csv          # 清洗后的成交明细（含滑点 bps、时段、成本）",
                "trades_fifo.csv          # FIFO 配对后的逐笔闭合交易",
                "strategy_summary.csv     # 策略维度汇总",
                "symbol_summary.csv       # 品种维度汇总",
                "exit_summary.csv         # 退出原因汇总",
                "holding_summary.csv      # 持仓区间汇总",
                "session_cost_summary.csv # 星期/月份/季度滑点汇总",
                "monthly_returns.csv      # 月度收益",
                "yearly_summary.csv       # 年度收益",
                "drawdown_episodes.csv    # 主要回撤区间",
                "metrics.json             # 全部指标（机器可读）",
                "report.md                # 本报告",
                *[f"{name}" for name in charts],
            ]
        )
        + "\n```\n")
    add(f"### {appendix_no}.2 复现命令\n")
    add("```bash\n"
        f"python analysis/trade_history_analysis.py --trades \"{trades_path}\" --equity \"{equity_path}\""
        + (f" --benchmark \"{benchmark_path}\"" if benchmark_path else "")
        + f" --ohlcv-dir data/binance/1d --out-dir \"{out_dir}\" --label \"{label}\"\n"
        "```\n")
    add(f"### {appendix_no}.3 假设与局限\n")
    if warnings:
        for warning in warnings:
            add(f"- {warning}")
    else:
        add("- 无额外警告。")
    add("- FIFO 配对假设同一 symbol 的多空仓位按净头寸管理；若日志中存在对冲/双向持仓，需要按 position_id 重新分组。")
    add("- 滑点按 `fill_price` 与 `theoretical_price` 的差异计算；若日志没有 `theoretical_price`，"
        "则用 `slip` 字段反推参考价。")
    add("- Sharpe/Sortino 使用日频收益与 365.25 年化，未扣无风险利率；不同频率下数值不可直接比较。")
    add("- 价格特征仅使用 entry_date 之前最近一个交易日的数据，避免未来函数；OHLCV 覆盖不足的区间会缺失。")
    add("")


def build_report(
    *,
    label: str,
    generated_at: str,
    trades_path: Path,
    equity_path: Path,
    benchmark_path: Path | None,
    out_dir: Path,
    fill_diagnostics: dict[str, Any],
    fifo_diagnostics: dict[str, Any],
    account: dict[str, Any],
    trade_metrics: dict[str, Any],
    trades: pd.DataFrame,
    fills: pd.DataFrame,
    strategy_summary: pd.DataFrame,
    symbol_summary: pd.DataFrame,
    exit_summary: pd.DataFrame,
    side_summary: pd.DataFrame,
    holding_summary: pd.DataFrame,
    feature_coverage: dict[str, Any],
    feature_summaries: dict[str, pd.DataFrame],
    cost_diagnostics: dict[str, Any],
    cost_summaries: dict[str, pd.DataFrame],
    benchmark: dict[str, Any],
    charts: list[str],
    comparison: pd.DataFrame | None,
    warnings: list[str],
) -> str:
    lines: list[str] = []
    add = lines.append
    best_strategy, worst_strategy = _report_summary(
        label,
        generated_at,
        trades_path,
        equity_path,
        benchmark_path,
        out_dir,
        account,
        trade_metrics,
        strategy_summary,
        symbol_summary,
        benchmark,
        add,
    )
    _report_data_model(fill_diagnostics, fifo_diagnostics, add)
    _report_behavior(trade_metrics, strategy_summary, symbol_summary, exit_summary, holding_summary, add)
    _report_price_features(feature_coverage, feature_summaries, add)
    _report_time_series(account, add)
    _report_fifo_trades(trades, add)
    _report_account(account, trade_metrics, benchmark, add)
    _report_cost_overview(cost_diagnostics, cost_summaries, add)
    _report_cost_drivers(fills, cost_diagnostics, cost_summaries, add)
    _report_findings(
        account,
        trade_metrics,
        strategy_summary,
        cost_diagnostics,
        add,
        best_strategy,
        worst_strategy,
    )
    _report_recommendations(add)
    _report_appendix(label, trades_path, equity_path, benchmark_path, out_dir, charts, comparison, warnings, add)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 输出与入口
# ---------------------------------------------------------------------------


def _json_safe(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, pd.Timestamp):
        return value.isoformat()
    if isinstance(value, np.integer):
        return int(value)
    if isinstance(value, np.floating):
        number = float(value)
        return number if math.isfinite(number) else None
    if isinstance(value, np.bool_):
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
    normalized = frame.copy()
    for column in normalized.columns:
        if pd.api.types.is_datetime64_any_dtype(normalized[column]):
            normalized[column] = normalized[column].dt.strftime("%Y-%m-%d")
    return _json_safe(normalized.to_dict(orient="records"))


def _save_core_tables(
    out_dir: Path,
    fills: pd.DataFrame,
    trades: pd.DataFrame,
    strategy_summary: pd.DataFrame,
    symbol_summary: pd.DataFrame,
    exit_summary: pd.DataFrame,
    holding_summary: pd.DataFrame,
    written: dict[str, Path],
) -> None:
    fill_columns = [
        "order_id",
        "symbol",
        "side",
        "signal_time",
        "fill_time",
        "qty",
        "fill_price",
        "reference_price",
        "theoretical_price",
        "commission",
        "slip_unit",
        "slip_bps",
        "commission_bps",
        "total_cost_bps",
        "notional",
        "strategy",
        "exit_reason",
        "weekday_name",
        "month",
        "quarter",
        "year",
        "session",
        "is_maker",
        "modeled_total",
    ]
    fill_view = fills[[column for column in fill_columns if column in fills.columns]].copy()
    for column in ["signal_time", "fill_time"]:
        if column in fill_view.columns:
            fill_view[column] = pd.to_datetime(fill_view[column]).dt.strftime("%Y-%m-%d %H:%M:%S")
    path = out_dir / "fills_clean.csv"
    fill_view.to_csv(path, index=False, encoding="utf-8-sig")
    written["fills_clean"] = path

    path = out_dir / "trades_fifo.csv"
    trades.to_csv(path, index=False, encoding="utf-8-sig")
    written["trades_fifo"] = path

    for name, frame in [
        ("strategy_summary", strategy_summary),
        ("symbol_summary", symbol_summary),
        ("exit_summary", exit_summary),
        ("holding_summary", holding_summary),
    ]:
        path = out_dir / f"{name}.csv"
        frame.to_csv(path, index=False, encoding="utf-8-sig")
        written[name] = path


def _save_account_tables(out_dir: Path, account_series: dict[str, Any], written: dict[str, Path]) -> None:
    monthly = account_series["monthly_returns"]
    monthly_frame = pd.DataFrame({"month": monthly.index.strftime("%Y-%m"), "return": monthly.values})
    path = out_dir / "monthly_returns.csv"
    monthly_frame.to_csv(path, index=False, encoding="utf-8-sig")
    written["monthly_returns"] = path

    yearly = account_series["yearly_returns"]
    yearly_frame = pd.DataFrame({"year": yearly.index.year, "return": yearly.values})
    path = out_dir / "yearly_summary.csv"
    yearly_frame.to_csv(path, index=False, encoding="utf-8-sig")
    written["yearly_summary"] = path

    drawdowns = account_series.get("drawdown_episodes")
    if isinstance(drawdowns, pd.DataFrame) and not drawdowns.empty:
        path = out_dir / "drawdown_episodes.csv"
        drawdowns.to_csv(path, index=False, encoding="utf-8-sig")
        written["drawdown_episodes"] = path


def _save_cost_summary(out_dir: Path, cost_summaries: dict[str, pd.DataFrame], written: dict[str, Path]) -> None:
    combined = []
    for dimension, frame in cost_summaries.items():
        if frame is None or frame.empty:
            continue
        copy = frame.copy()
        copy.insert(0, "dimension", dimension)
        combined.append(copy)
    if combined:
        path = out_dir / "session_cost_summary.csv"
        pd.concat(combined, ignore_index=True).to_csv(path, index=False, encoding="utf-8-sig")
        written["session_cost_summary"] = path


def _save_metrics_json(
    out_dir: Path,
    account: dict[str, Any],
    trade_metrics: dict[str, Any],
    fill_diagnostics: dict[str, Any],
    fifo_diagnostics: dict[str, Any],
    strategy_summary: pd.DataFrame,
    symbol_summary: pd.DataFrame,
    exit_summary: pd.DataFrame,
    holding_summary: pd.DataFrame,
    feature_coverage: dict[str, Any],
    feature_summaries: dict[str, pd.DataFrame],
    cost_diagnostics: dict[str, Any],
    cost_summaries: dict[str, pd.DataFrame],
    benchmark: dict[str, Any],
    label: str,
    generated_at: str,
    warnings: list[str],
    comparison: pd.DataFrame | None,
    written: dict[str, Path],
) -> None:
    payload = {
        "label": label,
        "generated_at": generated_at,
        "data_quality": fill_diagnostics,
        "fifo": fifo_diagnostics,
        "account": account,
        "trades": trade_metrics,
        "by_strategy": _records(strategy_summary),
        "by_symbol": _records(symbol_summary),
        "by_exit_reason": _records(exit_summary),
        "by_holding_bucket": _records(holding_summary),
        "feature_coverage": feature_coverage,
        "feature_summaries": {key: _records(value) for key, value in feature_summaries.items()},
        "execution": cost_diagnostics,
        "execution_summaries": {key: _records(value) for key, value in cost_summaries.items()},
        "benchmark": benchmark,
        "warnings": warnings,
        "comparison": _records(comparison),
    }
    path = out_dir / "metrics.json"
    path.write_text(json.dumps(_json_safe(payload), ensure_ascii=False, indent=2), encoding="utf-8")
    written["metrics"] = path


def save_outputs(
    *,
    out_dir: Path,
    fills: pd.DataFrame,
    trades: pd.DataFrame,
    account: dict[str, Any],
    account_series: dict[str, Any],
    trade_metrics: dict[str, Any],
    fill_diagnostics: dict[str, Any],
    fifo_diagnostics: dict[str, Any],
    strategy_summary: pd.DataFrame,
    symbol_summary: pd.DataFrame,
    exit_summary: pd.DataFrame,
    side_summary: pd.DataFrame,
    holding_summary: pd.DataFrame,
    feature_coverage: dict[str, Any],
    feature_summaries: dict[str, pd.DataFrame],
    cost_diagnostics: dict[str, Any],
    cost_summaries: dict[str, pd.DataFrame],
    benchmark: dict[str, Any],
    label: str,
    generated_at: str,
    warnings: list[str],
    comparison: pd.DataFrame | None,
) -> dict[str, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, Path] = {}
    _save_core_tables(
        out_dir,
        fills,
        trades,
        strategy_summary,
        symbol_summary,
        exit_summary,
        holding_summary,
        written,
    )
    _save_account_tables(out_dir, account_series, written)
    _save_cost_summary(out_dir, cost_summaries, written)
    _save_metrics_json(
        out_dir,
        account,
        trade_metrics,
        fill_diagnostics,
        fifo_diagnostics,
        strategy_summary,
        symbol_summary,
        exit_summary,
        holding_summary,
        feature_coverage,
        feature_summaries,
        cost_diagnostics,
        cost_summaries,
        benchmark,
        label,
        generated_at,
        warnings,
        comparison,
        written,
    )
    return written


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="交易历史日志建模与绩效/成本分析")
    parser.add_argument("--trades", required=True, help="trades.csv / fills 明细")
    parser.add_argument("--equity", required=True, help="equity.csv 权益曲线")
    parser.add_argument("--benchmark", default=None, help="benchmark.csv（可选）")
    parser.add_argument("--ohlcv-dir", default="data/binance/1d", help="日线 OHLCV 目录（可选）")
    parser.add_argument("--out-dir", required=True, help="输出目录")
    parser.add_argument("--label", default=None, help="数据集标签")
    parser.add_argument("--dust-notional", type=float, default=1.0, help="低于该名义金额的残差交易视为 dust")
    parser.add_argument("--compare-dir", default=None, help="批量对比目录（包含多个含 trades.csv/equity.csv 的子目录）")
    return parser.parse_args(argv)


def _feature_group_summaries(ohlcv_dir: Path | None, benchmark_path: Path | None, trades: pd.DataFrame) -> tuple[dict[str, Any], dict[str, pd.DataFrame]]:
    feature_trades, feature_coverage = add_market_features(trades, ohlcv_dir, benchmark_path)
    feature_column_map = {
        "vol_20d": "mkt_vol_20d" if "mkt_vol_20d" in feature_trades.columns else "bench_vol_20d",
        "ma_60d_dist": "mkt_ma_60d_dist" if "mkt_ma_60d_dist" in feature_trades.columns else "bench_ma_60d_dist",
        "price_percentile_90d": "mkt_price_percentile_90d",
    }
    feature_summaries: dict[str, pd.DataFrame] = {}
    for name, column in feature_column_map.items():
        summary = summarize_feature_quintiles(feature_trades, column, name)
        if not summary.empty:
            feature_summaries[name] = summary
    return feature_coverage, feature_summaries


def _cost_group_summaries(fills: pd.DataFrame, fill_diagnostics: dict[str, Any]) -> tuple[dict[str, Any], dict[str, pd.DataFrame]]:
    cost_diagnostics = execution_cost_diagnostics(fills)
    cost_summaries = {
        "weekday_name": summarize_costs(fills, "weekday_name"),
        "month": summarize_costs(fills, "month"),
        "quarter": summarize_costs(fills, "quarter"),
        "year": summarize_costs(fills, "year"),
        "side": summarize_costs(fills, "side"),
        "symbol": summarize_costs(fills, "symbol"),
    }
    if fill_diagnostics.get("has_intraday_time"):
        cost_summaries["session"] = summarize_costs(fills, "session")
    return cost_diagnostics, cost_summaries


def _load_comparison(out_dir: Path, args: argparse.Namespace) -> pd.DataFrame | None:
    comparison = None
    if args.compare_dir:
        compare_path = Path(args.compare_dir).expanduser().resolve()
        if compare_path.exists():
            comparison = compare_archived_runs(
                compare_path, out_dir / "comparison", dust_notional=args.dust_notional
            )
    return comparison


def _collect_warnings(
    fifo_diagnostics: dict[str, Any],
    trade_metrics: dict[str, Any],
    args: argparse.Namespace,
    fill_diagnostics: dict[str, Any],
    cost_diagnostics: dict[str, Any],
    feature_coverage: dict[str, Any],
) -> list[str]:
    warnings: list[str] = []
    if not fill_diagnostics.get("has_intraday_time"):
        warnings.append(
            "成交时间仅到日粒度（00:00），无法还原真实小时级 session；报告使用星期/月份/季度作为成交时段代理。"
        )
    if cost_diagnostics.get("slip_std_bps", 1.0) < 0.01:
        warnings.append(
            "滑点列几乎为常数（标准差 < 0.01 bps），说明该日志使用固定滑点模型；"
            "时段间滑点差异主要反映成交量/名义金额，而非真实市场冲击。"
        )
    if fifo_diagnostics.get("dust_trades", 0):
        warnings.append(
            f"FIFO 产生 {fifo_diagnostics['dust_trades']} 笔 dust/残差交易（名义金额 < {args.dust_notional}），"
            "已从收益统计中剔除，但仍保留在 trades_fifo.csv 中。"
        )
    if fifo_diagnostics.get("open_lots", 0):
        warnings.append(
            f"存在 {fifo_diagnostics['open_lots']} 个未平仓 lot（名义金额 {_fmt_money(fifo_diagnostics.get('open_lot_notional'))}），"
            "通常来自日志截断或浮点残差；未计入闭合交易统计。"
        )
    if feature_coverage.get("total_trades", 0):
        coverage_ratio = feature_coverage.get("trades_with_symbol_features", 0) / feature_coverage["total_trades"]
        if coverage_ratio < 0.5:
            warnings.append(
                f"仅 {coverage_ratio:.1%} 的交易能匹配到品种级 OHLCV 特征；"
                "价格特征结论的解释力有限，建议补齐历史行情或使用基准特征替代。"
            )
    if not math.isfinite(trade_metrics.get("profit_factor", np.nan)):
        warnings.append("Profit Factor 为无穷大（没有亏损交易或亏损为 0），报告中以“—”展示。")
    return warnings


def _render_outputs(
    out_dir: Path,
    fifo_diagnostics: dict[str, Any],
    trade_metrics: dict[str, Any],
    account_series: dict[str, Any],
    generated_at: str,
    fills: pd.DataFrame,
    account: dict[str, Any],
    label: str,
    fill_diagnostics: dict[str, Any],
    equity_frame: pd.DataFrame,
    equity_path: Path,
    trades_path: Path,
    benchmark_path: Path | None,
    trades: pd.DataFrame,
    benchmark: dict[str, Any],
    benchmark_series: pd.Series | None,
    comparison: pd.DataFrame | None,
    cost_diagnostics: dict[str, Any],
    cost_summaries: dict[str, pd.DataFrame],
    exit_summary: pd.DataFrame,
    feature_coverage: dict[str, Any],
    feature_summaries: dict[str, pd.DataFrame],
    holding_summary: pd.DataFrame,
    side_summary: pd.DataFrame,
    strategy_summary: pd.DataFrame,
    symbol_summary: pd.DataFrame,
    warnings: list[str],
) -> dict[str, Path]:
    charts = make_charts(
        out_dir,
        label,
        equity_frame,
        account_series,
        benchmark_series,
        trades,
        feature_summaries,
        cost_summaries,
        fills,
    )

    report = build_report(
        label=label,
        generated_at=generated_at,
        trades_path=trades_path,
        equity_path=equity_path,
        benchmark_path=benchmark_path,
        out_dir=out_dir,
        fill_diagnostics=fill_diagnostics,
        fifo_diagnostics=fifo_diagnostics,
        account=account,
        trade_metrics=trade_metrics,
        trades=trades,
        fills=fills,
        strategy_summary=strategy_summary,
        symbol_summary=symbol_summary,
        exit_summary=exit_summary,
        side_summary=side_summary,
        holding_summary=holding_summary,
        feature_coverage=feature_coverage,
        feature_summaries=feature_summaries,
        cost_diagnostics=cost_diagnostics,
        cost_summaries=cost_summaries,
        benchmark=benchmark,
        charts=charts,
        comparison=comparison,
        warnings=warnings,
    )

    written = save_outputs(
        out_dir=out_dir,
        fills=fills,
        trades=trades,
        account=account,
        account_series=account_series,
        trade_metrics=trade_metrics,
        fill_diagnostics=fill_diagnostics,
        fifo_diagnostics=fifo_diagnostics,
        strategy_summary=strategy_summary,
        symbol_summary=symbol_summary,
        exit_summary=exit_summary,
        side_summary=side_summary,
        holding_summary=holding_summary,
        feature_coverage=feature_coverage,
        feature_summaries=feature_summaries,
        cost_diagnostics=cost_diagnostics,
        cost_summaries=cost_summaries,
        benchmark=benchmark,
        label=label,
        generated_at=generated_at,
        warnings=warnings,
        comparison=comparison,
    )
    report_path = out_dir / "report.md"
    report_path.write_text(report, encoding="utf-8")
    written["report"] = report_path
    return written


def _print_run_summary(
    out_dir: Path,
    trade_metrics: dict[str, Any],
    account: dict[str, Any],
    label: str,
    fill_diagnostics: dict[str, Any],
    trades: pd.DataFrame,
    written: dict[str, Path],
) -> None:
    print(f"[ok] label={label}")
    print(
        f"[ok] fills={fill_diagnostics['valid_fills']:,} closed_trades={len(trades):,} "
        f"effective={trade_metrics.get('trades', 0):,}"
    )
    print(
        f"[ok] total_return={account['total_return']:.4%} sharpe={account['sharpe']:.3f} "
        f"mdd={account['max_drawdown']:.4%} profit_factor={trade_metrics.get('profit_factor')}"
    )
    print(f"[ok] output={out_dir}")
    for name, path in written.items():
        print(f"     - {name}: {path.name}")


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    trades_path = Path(args.trades).expanduser().resolve()
    equity_path = Path(args.equity).expanduser().resolve()
    benchmark_path = Path(args.benchmark).expanduser().resolve() if args.benchmark else None
    ohlcv_dir = Path(args.ohlcv_dir).expanduser().resolve() if args.ohlcv_dir else None
    out_dir = Path(args.out_dir).expanduser().resolve()
    label = args.label or trades_path.parent.name
    generated_at = pd.Timestamp.now().strftime("%Y-%m-%d %H:%M:%S")

    if not trades_path.exists():
        raise FileNotFoundError(f"trades file not found: {trades_path}")
    if not equity_path.exists():
        raise FileNotFoundError(f"equity file not found: {equity_path}")

    fills, fill_diagnostics = load_fills(trades_path)
    trades, fifo_diagnostics = reconstruct_fifo(fills, dust_notional=args.dust_notional)
    equity_frame = load_equity(equity_path)
    account, account_series = compute_account_metrics(equity_frame)
    trade_metrics = compute_trade_metrics(trades)

    if trades.empty:
        raise ValueError("FIFO reconstruction produced no closed trades")
    strategy_summary = summarize_groups(trades, "entry_strategy")
    symbol_summary = summarize_groups(trades, "symbol")
    exit_summary = summarize_groups(trades, "exit_reason")
    side_summary = summarize_groups(trades, "direction")
    holding_summary = summarize_groups(trades, "holding_bucket")

    feature_coverage, feature_summaries = _feature_group_summaries(ohlcv_dir, benchmark_path, trades)

    cost_diagnostics, cost_summaries = _cost_group_summaries(fills, fill_diagnostics)

    benchmark_series = load_benchmark(benchmark_path)
    benchmark = benchmark_diagnostics(account_series["equity"], benchmark_series)

    comparison = _load_comparison(out_dir, args)

    warnings = _collect_warnings(
        fifo_diagnostics,
        trade_metrics,
        args,
        fill_diagnostics,
        cost_diagnostics,
        feature_coverage,
    )

    written = _render_outputs(
        out_dir,
        fifo_diagnostics,
        trade_metrics,
        account_series,
        generated_at,
        fills,
        account,
        label,
        fill_diagnostics,
        equity_frame,
        equity_path,
        trades_path,
        benchmark_path,
        trades,
        benchmark,
        benchmark_series,
        comparison,
        cost_diagnostics,
        cost_summaries,
        exit_summary,
        feature_coverage,
        feature_summaries,
        holding_summary,
        side_summary,
        strategy_summary,
        symbol_summary,
        warnings,
    )

    _print_run_summary(out_dir, trade_metrics, account, label, fill_diagnostics, trades, written)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
