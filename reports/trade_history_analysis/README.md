# 交易历史日志分析：产物索引

**主报告（单文件）**：

- `docs/research/trade_history_log_analysis_20261201.html` — 自包含 HTML，图表已内嵌，可直接用浏览器打开/打印为 PDF
- `docs/research/trade_history_log_analysis_20261201.md` — Markdown 源文件

本目录仅保留可复现产物，不再单独维护分析结论：

```text
reports/trade_history_analysis/
├─ main_10syms/            # 主分析：report.md、metrics.json、trades_fifo.csv、图表
├─ exec_cost_60syms/       # 成本补充：report.md、metrics.json、session_cost_summary.csv、图表
├─ deep_dive/              # 深度检验：bootstrap、alpha/beta、成本压力、R、暴露、对账、执行漏斗
└─ main_10syms/comparison/ # 5 组回测横向对比
```

复现脚本与测试：

- `analysis/trade_history_analysis.py`
- `analysis/trade_history_deep_analysis.py`
- `tests/test_trade_history_analysis.py`
- `tests/test_trade_history_deep_analysis.py`

> `reports/*/` 在 `.gitignore` 中，产物不会自动进入 git；可用脚本随时重生成。
