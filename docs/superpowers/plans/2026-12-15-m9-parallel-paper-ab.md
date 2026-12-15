# M9 · 多策略版本并行模拟盘 A/B 对比实施计划

> 日期：2026-12-15  
> 对应规格书：[2026-12-15-m9-parallel-paper-ab-design.md](../specs/2026-12-15-m9-parallel-paper-ab-design.md)

## 实施步骤

1. **数据库迁移与 ORM 模型**
   - 新增 `src/alphapilot/db/migrations/sql/0003_m9_parallel_paper_ab.sql` 与 Alembic 版本 `20261215_0003_m9_parallel_paper_ab.py`。
   - 更新 `src/alphapilot/db/models.py`：`PaperAccountRow.pin_strategy_version` 与 `PaperAbExperimentRow`。
2. **策略版本与模拟盘并行执行层**
   - `services/strategy_versions.py`：`create_strategy_version_from_production` 跳过 `pin_strategy_version = true` 的账户；新增 `list_strategy_versions`。
   - `services/paper.py`：`ensure_account` 支持 `pin_strategy_version`；新增 `create_ab_experiment` 与 `replay_ab_experiment`（对 Champion/Challenger 双版本同快照回放，均遵守封存窗口护栏）。
   - `worker/production.py`：`handle_data_update` 串联投递全部活跃 `forward` 模拟盘账户（含并行影子账户）。
3. **R9 安全 A/B 查询与对比服务 + FastAPI 路由 + CLI**
   - 新增 `src/alphapilot/services/paper_ab_query.py`（纯 stdlib/math + SQLAlchemy，零 `quant`/`data`/`pipeline` 依赖）：实现 `compute_ab_comparison`（对齐共同交易日、重基准净值、IR、配对 t 检验、小样本功效警示）、`list_strategy_versions`、`list_ab_experiments`、`create_ab_experiment`、`compare_accounts`。
   - 更新 `services/ops.py`、`api/deps.py`、`api/app.py`、`api/routes/ops.py` 挂载 `/api/v1/strategy-versions`、`/api/v1/paper/ab`、`/api/v1/paper/compare`，并执行 `make openapi`。
   - 更新 `cli/production.py` 新增 `ap trade ab-create`、`ap trade ab-replay`、`ap trade ab-compare`。
4. **Web 控制台多账户切换与 A/B 对比视图**
   - 更新 `web/src/api/{keys,types,queries}.ts` 与 `web/src/features/paper/PaperPage.tsx`（顶部账户切换栏 + 「多版本 A/B 对比」面板 + 新建实验表单 + 重基准/超额叠加 ECharts 图 + 小样本诚实性横幅）。
5. **TDD 单元、Postgres 16 集成与前端测试验收**
   - 新增 `tests/unit/test_m9_parallel_paper_ab.py`（对齐统计/小样本警示/FastAPI 路由与 RBAC 契约）。
   - 新增 `tests/integration/test_parallel_paper_ab_m9.py`（真实 Postgres 16：`0003` 迁移、版本锁定不被 `promote` 覆盖、双版本并行回放与对账、A/B 对比 API 全链路）。
   - 新增 `web/src/test/paper_ab.test.tsx`（多账户切换、A/B 对比视图与小样本诚实性横幅渲染）。
   - 全量 `ruff`、`mypy`、`lint-imports`（11/11 KEPT）、离线单测、真实 Postgres 16 集成测试、`pnpm -C web typecheck/test/build`、OpenAPI 0 漂移与 `mkdocs build --strict`。
