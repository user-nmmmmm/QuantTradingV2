"""深度检验函数的轻量回归测试。"""
import numpy as np
import pandas as pd

from analysis.trade_history_deep_analysis import (
    alpha_beta,
    bootstrap_trade_ci,
    probabilistic_sharpe,
)


def test_probabilistic_sharpe_positive_series():
    returns = pd.Series(np.sin(np.linspace(0, 20 * np.pi, 500)) * 0.005 + 0.002)
    result = probabilistic_sharpe(returns)

    assert result["available"]
    assert 0.0 <= result["psr"] <= 1.0
    assert result["annualized_sharpe"] > 0


def test_alpha_beta_recovers_synthetic_beta():
    rng = np.random.default_rng(11)
    dates = pd.date_range("2020-01-01", periods=400, freq="D")
    bench_returns = rng.normal(0.0, 0.01, len(dates))
    strategy_returns = 0.0002 + 0.5 * bench_returns
    equity = pd.Series(100.0 * np.cumprod(1.0 + strategy_returns), index=dates)
    benchmark = pd.Series(100.0 * np.cumprod(1.0 + bench_returns), index=dates)

    result = alpha_beta(equity, benchmark)

    assert result["available"]
    assert abs(result["beta"] - 0.5) < 1e-6
    assert abs(result["alpha_annualized"] - 0.0002 * 365.25) < 1e-6


def test_bootstrap_trade_ci_is_deterministic_and_bounded():
    trades = pd.DataFrame(
        {
            "net_pnl": [10.0, -5.0, 20.0, -8.0, 3.0, -1.0, 15.0, -10.0],
            "net_return": [0.1, -0.05, 0.2, -0.08, 0.03, -0.01, 0.15, -0.10],
            "is_dust": [False] * 8,
        }
    )
    result = bootstrap_trade_ci(trades, n_boot=300)

    assert result["n_trades"] == 8
    assert 0.0 <= result["win_rate"]["p05"] <= result["win_rate"]["p95"] <= 1.0
    assert result["profit_factor"]["p05"] <= result["profit_factor"]["p95"]
