# AlphaPilot M9 多策略版本并行模拟盘 A/B 对比设计规格书

> 状态：**已批准并实施** · 版本 v1.0 · 日期 2026-12-15  
> 上级权威规格书：[2026-11-08-alphapilot-design.md](2026-11-08-alphapilot-design.md)（§12 待定项关闭）  
> 约束基准：[诚实性宪章](../../honesty-charter.md) · [ADR-0001..0008](../../adr/README.md) · 架构依赖契约 `L0` & `R1`–`R10`

---

## 0. 一句话

**支持多个不可变 `strategy_version` 在独立、版本锁定的模拟盘账户上并行运行（同日、同快照、同成本与风控口径），并提供对齐共同交易日的净值对比、超额信息比率、配对显著性检验与小样本统计功效警示。**

---

## 1. 背景与目标

在 M6 生产闭环中，系统默认只有一个活跃策略版本（`strategy_versions.status = 'active'`），每次因子上线审批都会把全部活跃 `forward` 模拟盘账户统一切换到最新版本。这使得项目所有者在决定是否切换或保留新版本前，无法把旧版本（Champion）与新版本（Challenger）放在完全相同的样本外前向行情下做影子对照（Shadow / A/B Testing）。

M9 解决以下核心需求：

| # | 目标 | 验收标准 |
|---|---|---|
| M9-G1 | **版本锁定（Pinned）并行模拟盘账户** | `ap.paper_accounts` 新增 `pin_strategy_version`（默认 `false`）；锁定账户在策略版本升版时不被覆盖 `strategy_version_id` |
| M9-G2 | **A/B 对照实验注册与并行执行** | 新增 `ap.paper_ab_experiments` 表（Alembic 迁移 `0003_m9_parallel_paper_ab`）；支持一键创建 Champion vs Challenger 锁定账户对；每日 `data.update` 串联自动为全部活跃 `forward` 账户并行投递独立 `pipeline.daily` 任务；支持同快照、同区间并行回放 |
| M9-G3 | **诚实对齐的 A/B 统计对比** | 仅基于两账户共同交易日交集重基准（rebased to 1.0）计算累计收益、年化收益、最大回撤、Sharpe、超额收益、跟踪误差、信息比率（IR）、配对日收益差 t 值与双侧 p 值、日胜率、换手与费用差；`n_common_days < 60` 时强制输出 `low_statistical_power` 警示 |
| M9-G4 | **严守分层与诚实性护栏** | `paper_ab_query.py` 严守 `R9`；并行回放触及封存窗口时逐版本触发 `SealedWindowError` 与 `paper_replay` 审计；生产流水线严守 `R7` 零 LLM；全局 Kill-Switch 激活时所有并行账户统一跳过调仓 |
| M9-G5 | **CLI、FastAPI 与 Web 控制台闭环** | 新增 `ap trade ab-create | ab-replay | ab-compare` CLI、`/api/v1/strategy-versions` 与 `/api/v1/paper/ab`、`/api/v1/paper/compare` 路由，以及 Web 模拟盘页多账户切换与 A/B 对比视图 |

---

## 2. 数据库变更（Alembic `0003_m9_parallel_paper_ab`）

1. **`ap.paper_accounts` 扩展**：
   ```sql
   ALTER TABLE ap.paper_accounts
     ADD COLUMN IF NOT EXISTS pin_strategy_version boolean NOT NULL DEFAULT false;
   ```
   - `pin_strategy_version = false`：跟随最新 `active` 策略版本（如主账户 `paper-main`，完全兼容 M4–M8）。
   - `pin_strategy_version = true`：永久绑定创建时指定的 `strategy_version_id`，`create_strategy_version_from_production` 更新语句增加 `AND NOT pin_strategy_version` 守卫。

2. **`ap.paper_ab_experiments` 新表**：
   - `id text PRIMARY KEY CHECK (id LIKE 'ab\_%')`
   - `name text NOT NULL`
   - `champion_account_id text NOT NULL REFERENCES ap.paper_accounts(id)`
   - `challenger_account_id text NOT NULL REFERENCES ap.paper_accounts(id)`
   - `champion_sv_id text NOT NULL REFERENCES ap.strategy_versions(id)`
   - `challenger_sv_id text NOT NULL REFERENCES ap.strategy_versions(id)`
   - `mode text NOT NULL CHECK (mode IN ('forward', 'replay'))`
   - `status text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed', 'archived'))`
   - `notes text NOT NULL DEFAULT ''`
   - `created_by text NOT NULL`
   - `created_at / updated_at timestamptz NOT NULL DEFAULT now()`
   - 约束：`CHECK (champion_account_id <> challenger_account_id)`。

3. **数据隔离**：`pipeline_runs`、`orders`、`trades`、`positions_daily`、`nav_daily`、`oms_events` 已全部以 `account_id` 分区，无需额外拆表。

---

## 3. A/B 对齐对比统计口径（诚实性约束）

给定 Champion 账户 $A$ 与 Challenger 账户 $B$ 的 `nav_daily` 序列：

1. **共同交易日交集**：取 $D = \text{dates}(A) \cap \text{dates}(B)$（升序）；若 $|D| = 0$，返回空对比与提示，绝不伪造 0 差异。
2. **重基准净值**：对 $t \in D$，令 $\tilde{N}_A(t) = N_A(t) / N_A(t_0)$、$\tilde{N}_B(t) = N_B(t) / N_B(t_0)$，相对净值 $\text{Spread}(t) = \tilde{N}_B(t) / \tilde{N}_A(t)$。
3. **单腿指标**（按 252 交易日年化）：累计收益、年化收益、年化波动率、Sharpe（无风险利率 0）、最大回撤、累计手续费、平均换手率、对账通过率。
4. **超额配对检验**：
   - 日超额收益序列 $d_t = r_B(t) - r_A(t)$（基于对齐后的重基准日收益，避免建仓起点错位）；
   - 年化超额收益 $\mu_{\text{ex}} = \bar{d} \times 252$，跟踪误差 $\text{TE} = s_d \sqrt{252}$，信息比率 $\text{IR} = \mu_{\text{ex}} / \text{TE}$；
   - 配对 $t$ 统计量 $t = \bar{d} / (s_d / \sqrt{n})$ 及双侧正态近似 $p = \text{erfc}(|t| / \sqrt{2})$；
   - 日胜率 $\text{WinRate} = \frac{1}{n}\sum \mathbb{I}(d_t > 0)$。
5. **小样本诚实性警示**：
   - 当 `n_common_days < 60` 时，`warnings` 必须包含 `low_statistical_power`（样本不足 60 个交易日，统计功效偏低，禁止仅凭短期表现决定切换）；
   - 当任一账户存在未通过每日对账的交易日时，`warnings` 必须包含 `unreconciled_days_present`。

---

## 4. API、Worker 与 Web 控制台

- **Worker 每日并行调度（`worker/production.py`）**：`handle_data_update` 在 `chain=True` 时，查询 `ap.paper_accounts WHERE mode = 'forward' AND status = 'active'`，为每个账户投递独立幂等 `pipeline.daily:{account_id}:{date}` 任务（主账户串联 `monitor.daily`，影子账户独立跑完并持久化 `nav_daily` / 对账）。
- **FastAPI 端点（`api/routes/ops.py` + `services/paper_ab_query.py`，严守 `R9`）**：
  - `GET /api/v1/strategy-versions`：列出所有不可变策略版本及因子清单；
  - `GET /api/v1/paper/ab`：列出已注册的 A/B 对比实验及两账户最新状态；
  - `POST /api/v1/paper/ab`（`approver` 及以上）：创建 A/B 实验并自动初始化两个 `pin_strategy_version=true` 的模拟盘账户（写审计链）；
  - `GET /api/v1/paper/compare?a=<acct_a>&b=<acct_b>&from=<date>`：返回共同交易日对齐的重基准净值、相对超额曲线、双腿与超额检验指标及诚实性警示。
- **Web 控制台（`web/src/features/paper/PaperPage.tsx`）**：
  - 顶部账户切换栏展示所有模拟盘账户（含绑定 `strategy_version` 序号与「锁定」徽标）；
  - 新增「多版本 A/B 对比」视图：支持查看/新建 A/B 实验、任意双账户重基准净值 + 超额曲线叠加图、双腿 KPI 对比表、超额 IR / t 值 / p 值卡片与小样本诚实性横幅。
