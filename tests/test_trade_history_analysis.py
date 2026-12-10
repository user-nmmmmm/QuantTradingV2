"""交易日志分析的 FIFO、账户指标与交易指标回归测试。"""
import numpy as np
import pandas as pd
import pytest

from analysis.trade_history_analysis import (
    compute_account_metrics,
    compute_trade_metrics,
    reconstruct_fifo,
)


def make_fills(rows):
    frame = pd.DataFrame(rows)
    frame["fill_time"] = pd.to_datetime(frame["fill_time"])
    frame["source_row"] = np.arange(len(frame))
    frame["reference_price"] = frame.get("reference_price", frame["fill_price"])
    frame["slip_unit"] = frame.get("slip_unit", 0.0)
    frame["strategy"] = frame.get("strategy", "Test")
    frame["exit_reason"] = frame.get("exit_reason", "test")
    frame["order_id"] = [f"o{index}" for index in range(len(frame))]
    frame["qty"] = frame["qty"].astype(float)
    frame["fill_price"] = frame["fill_price"].astype(float)
    frame["commission"] = frame.get("commission", 0.0)
    return frame


def test_fifo_long_round_trip():
    fills = make_fills(
        [
            {"symbol": "BTC-USDT", "side": "buy", "qty": 2, "fill_price": 100, "fill_time": "2024-01-01"},
            {"symbol": "BTC-USDT", "side": "sell", "qty": 1, "fill_price": 110, "fill_time": "2024-01-02"},
            {"symbol": "BTC-USDT", "side": "sell", "qty": 1, "fill_price": 90, "fill_time": "2024-01-03"},
        ]
    )
    trades, diagnostics = reconstruct_fifo(fills)

    assert diagnostics["closed_trades"] == 2
    assert trades["net_pnl"].tolist() == [10.0, -10.0]
    assert trades["holding_days"].tolist() == [1.0, 2.0]
    assert trades["direction"].tolist() == ["long", "long"]


def test_fifo_short_round_trip_and_fifo_order():
    fills = make_fills(
        [
            {"symbol": "ETH-USDT", "side": "short", "qty": 1, "fill_price": 100, "fill_time": "2024-01-01"},
            {"symbol": "ETH-USDT", "side": "short", "qty": 1, "fill_price": 120, "fill_time": "2024-01-02"},
            {"symbol": "ETH-USDT", "side": "cover", "qty": 2, "fill_price": 90, "fill_time": "2024-01-03"},
        ]
    )
    trades, _ = reconstruct_fifo(fills)

    assert trades["net_pnl"].tolist() == [10.0, 30.0]
    assert trades["entry_price"].tolist() == [100.0, 120.0]


def test_fifo_uses_reference_price_for_gross_and_slippage():
    fills = make_fills(
        [
            {"symbol": "BTC-USDT", "side": "buy", "qty": 1, "fill_price": 101, "fill_time": "2024-01-01",
             "reference_price": 100.0, "slip_unit": 1.0},
            {"symbol": "BTC-USDT", "side": "sell", "qty": 1, "fill_price": 109, "fill_time": "2024-01-02",
             "reference_price": 110.0, "slip_unit": 1.0},
        ]
    )
    trades, _ = reconstruct_fifo(fills)

    trade = trades.iloc[0]
    assert trade["gross_pnl_fill"] == 8.0
    assert trade["gross_pnl_reference"] == 10.0
    assert trade["slippage"] == 2.0
    # 净收益 = 参考价毛收益 - 滑点 - 手续费，也等于成交价毛收益 - 手续费。
    assert trade["net_pnl"] == 8.0


def test_account_metrics_drawdown_and_sharpe():
    equity = pd.DataFrame(
        {
            "timestamp": pd.date_range("2024-01-01", periods=4, freq="D"),
            "equity": [100.0, 110.0, 99.0, 120.0],
        }
    )
    metrics, series = compute_account_metrics(equity)

    assert metrics["total_return"] == pytest.approx(0.2)
    assert metrics["max_drawdown"] == pytest.approx(-0.1)
    assert metrics["max_drawdown_peak"] == "2024-01-02"
    assert metrics["max_drawdown_trough"] == "2024-01-03"
    assert len(series["equity"]) == 4
    assert np.isfinite(metrics["sharpe"])


def test_trade_metrics_win_rate_and_profit_factor():
    fills = make_fills(
        [
            {"symbol": "BTC-USDT", "side": "buy", "qty": 1, "fill_price": 100, "fill_time": "2024-01-01"},
            {"symbol": "BTC-USDT", "side": "sell", "qty": 1, "fill_price": 120, "fill_time": "2024-01-02"},
            {"symbol": "BTC-USDT", "side": "buy", "qty": 1, "fill_price": 100, "fill_time": "2024-02-01"},
            {"symbol": "BTC-USDT", "side": "sell", "qty": 1, "fill_price": 90, "fill_time": "2024-02-02"},
        ]
    )
    trades, _ = reconstruct_fifo(fills)
    metrics = compute_trade_metrics(trades)

    assert metrics["trades"] == 2
    assert metrics["win_rate"] == 0.5
    assert metrics["profit_factor"] == 2.0
    assert metrics["expectancy"] == 5.0


def test_blank_symbols_are_invalid_rather_than_the_string_nan():
    import numpy as np
    import pandas as pd

    from analysis.trade_history_analysis import _normalize_fill_columns, _validate_fills

    raw = pd.DataFrame({
        "order_id": ["1", "2", "3"], "symbol": [np.nan, "", None], "side": ["buy", "sell", "buy"],
        "fill_time": ["2024-01-01", "2024-01-02", "2024-01-03"],
        "qty": [1, 1, 1], "fill_price": [100, 110, 100], "commission": [0, 0, 0],
    })
    frame = _normalize_fill_columns(raw)
    reasons = _validate_fills(frame)

    assert not frame["is_valid"].any()
    assert all(reason.endswith("missing_symbol") for reason in reasons)
