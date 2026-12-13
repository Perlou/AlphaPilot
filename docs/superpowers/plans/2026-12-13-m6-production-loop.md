# M6 · 生产闭环 实施计划

> 对应 `ROADMAP.md` M6、`docs/superpowers/specs/2026-11-08-alphapilot-design.md` §5.4/§5.7/§6.2/§10 与 `docs/design/agents.md` §8。  
> 分支：`feat/m6-production-loop`

## 1. 架构约束核对
- **L0**：`agents/monitor` 位于 `agents` 层，不依赖 `db`/`services`/`quant`/`data`/`trading`，通过 `MonitorDeps` 注入只读数据源与审批写入接口（满足 `R6` & `L0`）。
- **R7**：`pipeline/` 与 `services/paper.py` 中的每日流水线与 Kill-Switch 绝不引入 LLM。
- **R9**：`services/strategy_versions.py`（由 `approvals_pg.py` 调用，供 API 路径在同事务内生成 `strategy_versions`）保持纯 SQL/YAML，不引入 `quant`/`pipeline`/`data`/`trading`；运行时加载 `StrategyVersionSpec` 与调用 `compile_to_factor` 的逻辑置于 `services/paper.py`（仅由 `worker` 与 `cli` 引用）。
- **R10**：`tools/`、`agents/`、`mcp/` 绝不定义或调用 `decide()`；Monitor Graph 仅通过确定性白名单校验后提交 `approvals(kind='ops_action', status='pending')`，绝不提议 `release_kill_switch`。

## 2. 实施任务拆解

1. **策略版本与审批闭环**（`src/alphapilot/services/strategy_versions.py`、`src/alphapilot/services/approvals_pg.py`）
   - `ensure_initial_strategy_version`：自动用 `configs/strategy.yaml` 与内置 production 因子初始化 `seq=1` 活跃版本。
   - `promote` / `retire` 审批通过时在同事务中生成新不可变 `sv_<ULID>`（`seq+1`，旧 active 置 `superseded`）并维护 `strategy_version_factors` 与活跃模拟盘账户指向。
   - 补齐 `ops_action` 审批通过后的确定性执行：`release_kill_switch`（核验最新对账通过）、`pause_strategy`、`retire_factor`、`reduce_gross`、`no_action`、`rerun_data_update`、`rerun_pipeline`。
2. **数据刷新与沪深 300 股票池**（`src/alphapilot/data/refresh.py`、`src/alphapilot/cli/data.py`）
   - 支持 `hs300_current`（拉取沪深 300 成分股，自动附带 `known_biases`：当前成分股幸存者偏差、静态行业分类与停牌填充）和 `course_panel_v1`。
   - 增量写入 CAS 数据湖、执行质量检查并创建不可变快照 `snap_<ULID>`；补齐 `ap data update` CLI。
3. **模拟盘持久化运行、历史回放、对账与确定性 Kill-Switch**（`src/alphapilot/services/paper.py`）
   - 封装 `load_strategy_version_spec`（运行时经 `compile_to_factor` 将已批准 DSL 因子编译注册进隔离的 `FactorRegistry`）。
   - `run_day` / `replay_range`：
     - 信任边界校验：`forward` 禁用合成数据；`replay` 默认仅允许 `FORWARD` 区间，触及封存窗口无开关时抛 `SealedWindowError`（CLI 退出码 5），admin 加 `--allow-sealed-window` 时写入 `ap.trials(tool='paper_replay')` 与审计日志。
     - 崩溃幂等：`UNIQUE (account_id, trade_date)`、`orders.client_order_id`、`trades(account_id, trade_id)` 保证 Worker 中途被 kill 后重跑结果一致、无重复下单与成交。
     - 确定性 Kill-Switch：对账不一致、单日亏损超限（默认 -5%）、或流水线失败且存在挂单时，同步写入 `P1` 告警并调用 `ap.engage_kill_switch`。
4. **Monitor Graph**（`src/alphapilot/agents/monitor/{__init__,state,nodes,graph}.py` + `src/alphapilot/services/monitor.py`）
   - 拓扑：`collect → (无告警直接 report | 有告警 → diagnose → propose → report) → faithfulness → (重写最多 1 次或兜底日报) → END`，无 `interrupt()`。
   - 严格实现 `agents.md §8` 的 `Evidence`、`DiagnosisSet`、`ProposalSet`（6 动作白名单、对象存在性校验、kill-switch 过滤 `pause_strategy`、指纹去重）与 `faithfulness` 校验（数字池取自全部 `Evidence`），结果落库 `ap.daily_reports`。
5. **Worker 生产处理器与交易日 Scheduler**（`src/alphapilot/worker/production.py`、`src/alphapilot/worker/scheduler.py`、`src/alphapilot/cli/serve.py`）
   - 注册 `data.update`、`pipeline.daily`、`monitor.daily` 三个生产 job 处理器（支持串联调度）。
   - 实现 `TradingScheduler`（上海时间交易日 16:30 自动投递每日串联流水线 + 定时过期审批巡检）。
6. **CLI 与运维手册**（`src/alphapilot/cli/trade.py`、`src/alphapilot/cli/factor.py`、`src/alphapilot/cli/main.py`、`docs/runbook.md`）
   - 补齐 `ap factor list|show|promote|retire`、`ap trade paper --date|--replay`、`ap monitor report --date`。
   - 编写 `docs/runbook.md` 初版。
7. **测试与验收**
   - 离线单元测试：Monitor Graph 全分支与 faithfulness、HS300 刷新与 known_biases、Scheduler 与确定性 Kill-Switch。
   - 真实 PostgreSQL 16 集成测试（`tests/integration/test_production_m6.py`）：因子 promote 生成 `strategy_version` → 封存窗口校验 → 多日 replay 产出 NAV 且对账通过 → 模拟 Worker 中途崩溃后重跑幂等 → P1 触发 Kill-Switch → Monitor Graph 产出日报（`faithfulness_passed=True`）与 `ops_action` 审批 → 审计链校验。
