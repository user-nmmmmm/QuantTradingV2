# 交易历史建模与策略研发 Dev Roadmap

> 日期：2026-12-06  
> 依据：`docs/research/trade_history_log_analysis_20261201.md`（最终合并版报告）  
> 目标：把“回测日志复盘”升级为“统计可信、成本真实、容量可控、可监控、可实盘”的策略研发流水线。

---

## 0. 一句话目标

从“能算出收益与回撤”，升级为：

> **每一笔交易都能对账，每一个结论都有置信区间，每一份成本都含滑点/手续费/资金费，每一个策略都经过样本外、容量与压力测试，每一个实盘信号都有监控与熔断。**

---

## 1. 为什么需要这份 Roadmap：从复盘发现到研发任务

| 复盘发现 | 直接影响 | 对应研发任务 |
|---|---|---|
| 主分析 PF 1.155 的 90% bootstrap 区间 **0.845–1.591**，5% 分位低于 1 | 正优势不显著，不能直接加仓/实盘 | 统计显著性门禁、walk-forward、DSR/PSR |
| 单笔净收益均值区间 **-5.51%～-1.54%**，全为负 | 总利润依赖少数右尾大赢家 | 尾部依赖分析、R 倍数、稳健性测试 |
| StateSwitch **+711,725**，hard_stop **-613,971** | 止损/退出规则是最大亏损源 | hard_stop 逐笔审计、退出规则 A/B |
| 年化 alpha **+2.33%**（t=0.61），beta **0.003** | 没有显著 alpha，不能把收益归因于策略能力 | 基准回归、因子归因、alpha 门禁 |
| 在场时间 **13.63%**，平均投入 **2.81%**，最大 gross exposure **149%** | 资金利用率低，个别时点杠杆/重叠 | 风险预算、暴露上限、并发仓位控制 |
| 成本 breakeven **3.82x**，但 0.03%/day 资金费吃掉 **30.2%** 净利润 | 资金费是一阶风险，不是小数 | funding/borrow 账本、成本压力测试 |
| 1% ADV 容量约 **3.24x** 当前 $1M AUM（约 $3.2M） | 策略容量有限，不能无限放大 | 容量模型、participation 上限、AUM 门禁 |
| 止损成交滑点 **78.43 bps**，约为普通成交 42.68 bps 的 1.8 倍 | 止损“保险费”很贵 | 独立 stop slippage 模型、止损执行优化 |
| 分配决策 **48.49%** 被拒 | 信号漏斗损失近一半 | order lifecycle、拒绝原因归因 |
| rich 2019-11 后仅 **5.36%** 天数 active，2022 后权益走平 | health gating 主导了收益路径 | health gating counterfactual、事件研究 |
| 日志只有日粒度、主日志固定 5 bps、未计 funding | 无法评估真实 session/冲击/资金费 | 数据层升级、quote/mid、funding 数据 |

---

## 2. 路线图总览

| 阶段 | 时间 | 核心目标 | 关键交付 | 决策门 |
|---|---|---|---|---|
| **Phase 0：数据与对账基线** | 第 1–2 周 | 让数据可信、可复现、可对账 | 数据契约、对账 harness、funding/borrow 账本、自动化报告 | Gate 0：数据完整性 |
| **Phase 1：执行与成本真实性** | 第 3–5 周 | 让滑点/止损/容量接近真实 | 小时级时间、quote/mid、stop 模型、容量曲线 | Gate 1：成本可解释 |
| **Phase 2：策略与风险** | 第 5–8 周 | 修止损、控暴露、优化退出 | hard_stop 审计、退出 A/B、风险预算、health counterfactual | Gate 2：策略稳健 |
| **Phase 3：鲁棒性与验证** | 第 8–12 周 | 证明不是过拟合 | walk-forward、DSR/PSR、Monte Carlo、压力测试 | Gate 3：统计显著 |
| **Phase 4：生产化与监控** | 第 12–16 周 | 可监控、可熔断、可运维 | paper trading、监控面板、runbook、CI/CD | Gate 4：可实盘 |

> 排期假设：1–2 名工程师 + 1 名研究员；数据可得性是关键路径。若只能做一件事，先做 Phase 0 的对账与 funding，因为它们决定后续所有结论是否可信。

---

## 3. 详细任务

### Phase 0：数据与对账基线（第 1–2 周）

| ID | 任务 | 交付物 | 验收标准 | 工作量 | 依赖 |
|---|---|---|---|---|---|
| P0-1 | 建立统一成交/持仓数据契约 | `schemas/trade_fill.schema.json`、`schemas/position_lot.schema.json` | 字段含 `order_id`、`position_id`、`lot_id`、带时区时间戳、`quote/mid`、fee、funding、side、qty、price | M | 现有 `trades.csv` |
| P0-2 | FIFO 对账 harness | `analysis/reconciliation.py` + CI 测试 | 主分析与 `report.txt` 对账到 1e-5；rich 与 `close_events` 逐笔 100% 匹配 | S | P0-1 |
| P0-3 | 数据质量审计 | `analysis/data_quality_audit.py` | 缺失 bar、异常价格、退市/生存者偏差、拆分、时间对齐、look-ahead 检查 | M | 行情数据 |
| P0-4 | Funding/borrow 账本 | `analysis/funding_model.py` + 报告章节 | 支持 0.01%/0.03%/0.05%/0.10% 每日费率压力；输出调整后净收益/PF | M | 资金费率数据 |
| P0-5 | 报告自动化 | 一条命令生成最终 HTML/MD | 不手工改报告；图表/表格全部由脚本生成 | S | 现有两个分析脚本 |
| P0-6 | 数据快照与版本 | `data/manifest`、配置 hash | 任何报告可追溯到数据快照 + 代码 commit + 参数 | S | P0-1 |

**Phase 0 退出标准**：  
所有核心指标可对账；funding 压力进入指标；报告一条命令重生成；数据质量报告无 P0 级问题。

---

### Phase 1：执行与成本真实性（第 3–5 周）

| ID | 任务 | 交付物 | 验收标准 | 工作量 | 依赖 |
|---|---|---|---|---|---|
| P1-1 | 小时级成交时间 + quote/mid | 采集脚本、数据表 | `fill_time` 到秒；记录 mid、bid/ask、spread；支持 UTC session | L | 交易所 API |
| P1-2 | 止损滑点模型 | `analysis/stop_slippage.py` | 单独建模 stop fill；对比普通成交 42.68 bps 与止损 78.43 bps；输出 stop-limit/timeout 建议 | M | P1-1 |
| P1-3 | 订单生命周期漏斗 | `analysis/order_funnel.py` | signal → order → fill 的转化率、拒绝原因、部分成交、TTL、maker/taker | M | `execution_audit` |
| P1-4 | 容量/冲击模型 | `analysis/capacity.py` | participation vs ADV；1%/5% ADV 下的 AUM 上限；容量曲线 | M | P1-1、成交量数据 |
| P1-5 | 成本压力自动化 | 报告章节 + CSV | 1x/2x/3x 成本、0.03%/day funding 下的 PF/净收益/MDD | S | P0-4、P1-4 |
| P1-6 | 执行质量看板 | dashboard 页面 | 按策略/品种/时段展示滑点、成交率、参与率、止损滑点 | M | P1-1–P1-4 |

**Phase 1 退出标准**：  
滑点可分解为点差/波动/冲击/参与率；止损滑点单独建模；容量至少给出 1%/5% ADV 两档；成本压力进入常规报告。

---

### Phase 2：策略与风险（第 5–8 周）

| ID | 任务 | 交付物 | 验收标准 | 工作量 | 依赖 |
|---|---|---|---|---|---|
| P2-1 | hard_stop 逐笔审计 | `analysis/stop_audit.py` + 报告 | 50 笔 hard_stop 的止损距离、触发时点、滑点、跳空；对比 StateSwitch | M | 主分析逐笔数据 |
| P2-2 | 退出规则 A/B | 回测实验 + 统计 | 比较 hard_stop、时间止损、移动止损、分批止盈；以 OOS PF/Sharpe/DSR 判断 | L | P2-1、P3-1 |
| P2-3 | 风险预算与暴露控制 | `risk/budget.py` | 单品种风险贡献上限（BNB/ETH）、最大并发仓位、gross exposure 上限、波动率目标 | M | P0-1、P1-4 |
| P2-4 | Health gating counterfactual | `analysis/health_event_study.py` | 比较“继续交易”vs“被 gating”的 forward return；给出保留/调整/关闭建议 | M | rich 日志 |
| P2-5 | 弱策略降权/停机 | 策略注册表 + 规则 | TrendBreakdown、RangeMeanReversion 自动降权；连续亏损/滚动 PF 触发停机 | S | 策略注册表 |
| P2-6 | 尾部风险控制 | 风险模块 | 单笔最大亏损、连续亏损、R 倍数上限、空头硬止损 | S | P2-3 |

**Phase 2 退出标准**：  
hard_stop 亏损显著下降或被证明不可改善；风险贡献不再集中在单一品种；health gating 有明确的保留/调整决策；退出规则有 OOS 证据。

---

### Phase 3：鲁棒性与验证（第 8–12 周）

| ID | 任务 | 交付物 | 验收标准 | 工作量 | 依赖 |
|---|---|---|---|---|---|
| P3-1 | Walk-forward / rolling origin | `research/walk_forward.py` | 训练/验证/测试滚动；参数稳定性热力图 | L | P2-2 |
| P3-2 | 多重检验校正 | `research/deflated_sharpe.py` | PSR、DSR、bootstrap CI 进入报告；记录 trial 数 | M | P3-1 |
| P3-3 | 压力测试套件 | `research/stress_suite.py` | 2018/2020/2022/2023、funding shock、liquidity shock | M | P1-4、P0-4 |
| P3-4 | Monte Carlo / 风险路径 | `research/monte_carlo.py` | 权益分布、MDD 分布、risk of ruin、CVaR/Ulcer | M | P3-1 |
| P3-5 | Paper trading / shadow mode | shadow 执行日志 | 4–8 周 paper 成交；对比回测滑点/成交率/延迟 | L | P1-1–P1-4 |
| P3-6 | 模型卡/决策记录 | `docs/research/model_cards/` | 每个策略记录假设、适用 regime、失效条件、容量、成本 | S | P3-1–P3-5 |

**Phase 3 退出标准**：  
OOS PF/Sharpe 不显著恶化；DSR/PSR 达到门禁；paper 与回测的成本差异在容忍范围内；每个策略有模型卡。

---

### Phase 4：生产化与监控（第 12–16 周）

| ID | 任务 | 交付物 | 验收标准 | 工作量 | 依赖 |
|---|---|---|---|---|---|
| P4-1 | 实盘执行适配 | `live_trading/` 增强版 | 订单状态机、幂等、交易所对账、断线恢复 | L | P1-1–P1-4 |
| P4-2 | 实时监控 | dashboard + alerts | 暴露、回撤、滚动 PF、funding、滑点、health 状态 | M | P4-1 |
| P4-3 | CI/CD | GitHub Actions/workflow | FIFO/指标/成本/报告的回归测试；数据快照校验 | M | P0-2、P0-5 |
| P4-4 | Runbook | `docs/runbook/trading.md` | 数据延迟、拒单、funding spike、回撤突破的处置流程 | S | P4-2 |
| P4-5 | 实盘灰度 | 小资金/低杠杆 | 先 1 个策略/1 个品种，逐步扩容；每日对账 | L | Gate 0–3 |

**Phase 4 退出标准**：  
shadow/paper 运行 4–8 周；监控告警可用；runbook 演练通过；实盘前所有 Gate 通过。

---

## 4. 跨阶段工程纪律

### 4.1 数据纪律

- **单一事实来源**：成交、持仓、行情、资金费分别有 schema；禁止多份手工 CSV。
- **时间戳必须带时区**；`signal_time`、`order_time`、`fill_time`、`available_at` 分离，避免 look-ahead。
- **每一笔可追溯**：`order_id → lot_id → position_id → close_event_id` 全链路。
- **数据快照**：报告必须记录数据快照、代码 commit、参数 hash。

### 4.2 研究纪律

- **先对账，再分析**：任何指标先与原始 report/metrics 对账。
- **先看置信区间，再看点估计**：PF、胜率、Sharpe、alpha 都必须有 CI。
- **先做 OOS，再做优化**：退出规则、参数、品种选择都要 walk-forward。
- **先算成本，再谈收益**：手续费、滑点、funding、borrow 全部纳入。
- **不要挑最好的一组**：5 组回测要一起看；记录 trial 数，做 DSR/PSR。
- **不要用固定 5 bps 自我安慰**：主日志的固定滑点不能代表真实执行。

### 4.3 风险纪律

- **edge 不显著时不加杠杆**：PF 5% 分位 >1、单笔收益 CI >0、PSR >0.95 才考虑放大。
- **单品种/单策略风险贡献上限**：BNB/ETH 这类高波动品种要单独限额。
- **最大并发仓位与 gross exposure 上限**：避免 149% gross exposure、38 个并发 lot 这类簇聚。
- **资金费是硬约束**：0.03%/day 就能吃掉 30% 净利润，必须进入净值。
- **容量是硬约束**：1% ADV 只有约 3.24x 当前 AUM，超过后必须重新校准滑点。

### 4.4 工程纪律

- **一条命令重生成报告**：禁止手工改报告表格。
- **测试覆盖**：FIFO、指标、成本、对账、报告生成都要有回归测试。
- **模型卡**：每个策略记录假设、适用 regime、失效条件、容量、成本。
- **决策日志**：每次参数/规则变更记录动机、证据、OOS 结果、回滚条件。

---

## 5. 决策门（Go / No-Go）

| Gate | 通过标准 | 证据 | 不通过怎么办 |
|---|---|---|---|
| **Gate 0 数据** | 对账 100%；数据质量无 P0 问题；funding 可计算 | 对账报告、数据质量报告 | 先修数据，不进入策略优化 |
| **Gate 1 Edge** | PF 5% CI 下限 >1；单笔收益 CI >0；PSR >0.95；DSR >0.8 | bootstrap、PSR/DSR、OOS | 不加仓、不实盘；继续研究 |
| **Gate 2 Cost** | 2x 成本 + 0.03%/day funding 下 PF >1；容量 ≥ 目标 AUM | 成本压力、容量曲线 | 优化执行/缩小规模 |
| **Gate 3 Risk** | MDD/CVaR 在预算内；单品种风险贡献 <上限；无过度杠杆 | 风险报告、压力测试 | 降暴露/加对冲/停策略 |
| **Gate 4 Live** | Paper 4–8 周；成交率/滑点/延迟在容忍内；监控/runbook 就绪 | paper 对比、监控告警 | 延长 paper，不实盘 |

> 目标值不是教条：可根据策略类型、资金规模、风险偏好调整，但必须在实盘前写进模型卡。

---

## 6. 度量与验收指标

| 指标 | 当前（主分析） | 建议目标 | 说明 |
|---|---:|---:|---|
| Profit Factor 5% CI 下限 | 0.845 | > 1.0 | 统计显著 |
| 单笔净收益均值 90% CI | -5.51%～-1.54% | > 0 | 不能依赖右尾 |
| PSR | 0.744 | > 0.95 | Sharpe >0 的概率 |
| 长样本 DSR | 0.587 | > 0.80 | 多重检验校正 |
| alpha t 值 | 0.61 | > 2.0 | 基准回归 |
| 成本 breakeven | 3.82x | > 3x | 成本容忍度 |
| 0.03%/day funding 后 PF | 1.106 | > 1.0 | 资金费压力 |
| 1% ADV 容量 | 3.24x AUM | ≥ 目标 AUM | 容量约束 |
| 止损滑点 | 78.43 bps | < 50 bps | 执行优化 |
| 分配拒绝率 | 48.49% | 可解释/可优化 | 信号漏斗 |
| 最大 gross exposure | 149% | < 风险预算 | 暴露控制 |
| 单品种风险贡献 | BNB 31.24% | < 20%–25% | 风险集中 |
| health active 天数占比 | 5.36%（2019-11 后） | 有 counterfactual 结论 | gating 决策 |

---

## 7. 关键路径与排期假设

**关键路径**：

```text
数据契约/对账
  → funding/borrow 账本
    → 小时级时间 + quote/mid
      → stop slippage / 容量模型
        → hard_stop 审计 + 退出 A/B
          → walk-forward / DSR
            → paper trading
              → 实盘灰度
```

**排期假设**：

- 1–2 名工程师、1 名研究员；
- 数据可得：交易所历史成交/quote、funding rate、ADV；
- 现有 `analysis/trade_history_analysis.py`、`analysis/trade_history_deep_analysis.py`、`backtest/reporting/trades.py`、`core/broker/fill_service.py`、`live_trading/` 可复用；
- 16 周完成到 paper trading；实盘灰度另计。

---

## 8. 风险与缓解

| 风险 | 影响 | 缓解 |
|---|---|---|
| 拿不到小时级/quote 数据 | 无法验证 session/冲击 | 先用 paper trading 采集；与交易所/数据商合作 |
| Funding/borrow 数据缺失 | 高估收益 | 用保守压力测试；把 funding 作为硬门禁 |
| 过拟合 | OOS 失效 | walk-forward、DSR/PSR、参数稳定性、模型卡 |
| 容量不足 | 放大后滑点飙升 | 1%/5% ADV 容量门禁；分批/限价执行 |
| 止损滑点大 | 尾部亏损扩大 | stop-limit/时间止损；单独 stop 模型 |
| Health gating 过度保守 | 错过行情 | counterfactual/event study；参数敏感性 |
| 数据/报表手工化 | 不可复现 | 一条命令生成报告；CI 回归 |
| 实盘事故 | 资金损失 | 灰度、监控、runbook、熔断 |

---

## 9. 立即可执行的下一步（Next 10 Actions）

1. **P0-1** 定义 `trade_fill` / `position_lot` schema，先覆盖主分析 + rich 两份数据。
2. **P0-2** 把 FIFO 对账写成 CI 测试：主分析 vs `report.txt`、rich vs `close_events`。
3. **P0-4** 接入 funding/borrow 账本，先做 0.01%/0.03%/0.05%/0.10% 四档压力。
4. **P0-5** 把最终报告改成一条命令生成，禁止手工改表格。
5. **P2-1** 对 50 笔 hard_stop 做逐笔审计，输出止损距离/触发/滑点/跳空表。
6. **P2-3** 给 BNB/ETH 设置风险贡献上限，给 gross exposure/并发仓位设置硬上限。
7. **P1-2** 单独建模 stop slippage，对比普通成交 42.68 bps 与止损 78.43 bps。
8. **P1-4** 用 ADV 数据算 1%/5% 参与率下的容量曲线，写进模型卡。
9. **P2-4** 对 health gating 做 counterfactual，判断 2019-11 后仅 5.36% active 是保护还是过度保守。
10. **P3-5** 启动 paper trading，至少 4 周，对比回测 vs paper 的成交率/滑点/延迟。

---

## 10. 定义完成（Definition of Done）

一个策略要进入实盘，必须同时满足：

- [ ] 数据对账 100%，无 P0 数据质量问题；
- [ ] PF 5% CI 下限 >1，单笔收益 CI >0；
- [ ] PSR >0.95，长样本 DSR >0.8；
- [ ] alpha t >2，或明确说明策略是低 beta 绝对收益；
- [ ] 2x 成本 + 0.03%/day funding 下 PF >1；
- [ ] 1% ADV 容量 ≥ 目标 AUM；
- [ ] MDD/CVaR 在预算内，单品种风险贡献 <上限；
- [ ] hard_stop/退出规则有 OOS 证据；
- [ ] health gating 有 counterfactual 结论；
- [ ] paper trading 4–8 周，成交率/滑点/延迟达标；
- [ ] 监控、告警、runbook 就绪；
- [ ] 模型卡、决策日志、回滚条件完整。

---

> 这份 Roadmap 的核心不是“做更多分析”，而是把分析结论转化为**可执行的工程门禁**：数据不对不分析，edge 不显著不加仓，成本/资金费不过关不实盘，容量不够不放大，监控/runbook 不全不上线。
