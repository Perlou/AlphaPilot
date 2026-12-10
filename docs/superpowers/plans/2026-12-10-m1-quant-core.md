# M1 量化内核迁移 Implementation Plan

**Goal:** 将 `../qtc` 的数据层、量化内核、交易内核与每日流水线无 `sys.path` hack 迁移重构进 `alphapilot`，满足 Spec v1.3.2 的分层契约（`quant` 零依赖 `data`、Parquet CAS 自带 `symbol` 与 `trade_date`），交付 `ap data import-qtc|status|snapshot`、`ap backtest run`，并通过全部单元测试与 golden 对拍（`AP_REQUIRE_GOLDEN=1 AP_OFFLINE=1 pytest tests/unit tests/golden`）。

**Authoritative Refs:**
- [2026-11-08-alphapilot-design.md](file:///Users/perlou/Desktop/personal/AlphaPilot/docs/superpowers/specs/2026-11-08-alphapilot-design.md) v1.3.2（§5.1、§5.2、§5.7、§9、§10 M1）
- [quant-core.md](file:///Users/perlou/Desktop/personal/AlphaPilot/docs/design/quant-core.md)
- [testing-and-evals.md](file:///Users/perlou/Desktop/personal/AlphaPilot/docs/design/testing-and-evals.md)（§3–§4）
- [ADR-0006](file:///Users/perlou/Desktop/personal/AlphaPilot/docs/adr/0006-migrate-qtc-code-not-import.md)

---

## 依赖增量（对齐 `../qtc/venv` 数值栈）

- 运行时：`numpy>=2.5.4`、`pandas>=3.1.1`、`scipy>=1.18.1`、`scikit-learn>=1.9.1`、`statsmodels>=0.15.0`、`pyarrow>=26.0.1`、`duckdb>=2.0.0`、`akshare>=1.20.0`
- 开发：`pandas-stubs>=3.0.0`
- mypy：对 `akshare.*`、`duckdb.*`、`pyarrow.*`、`scipy.*`、`sklearn.*`、`statsmodels.*` 开启 `ignore_missing_imports = true`

---

## 拓扑迁移阶段（按 `quant-core.md` §2.2）

| 阶段 | 模块 | 迁移来源（`../qtc`） | 关键改动与测试 |
|---|---|---|---|
| **S0** | `core/manifest.py`、`core/runtime.py`、`core/markdown.py` | `mini_quant/config.py`、`_paths.py`、`monitor/markdown.py`、`ai_tools.set_seed` | 显式线程配置、确定性 seed、code_fingerprint；`tests/conftest.py` 补 `rng` fixture（sha256 派生） |
| **S1** | `quant/contracts.py`、`quant/config.py`、`quant/rules/{board,costs,tradability}.py` | `bt_core.py`、`factor_tools.py`、`mini_quant/{contracts,config}.py` | `quant/contracts.py` 定义 `FactorPanelLike` Protocol（保证 `quant` 零依赖 `data`）；302 创业板、主板 ST 2026-07-06 ±10%、Decimal `ROUND_HALF_UP`；`configs/strategy.yaml`、`configs/universe.yaml` |
| **S2** | `quant/stats/{ic,performance,multiple}.py` | `factor_tools.py`、`bt_core.py`、`ai_tools.py`、`portfolio_utils.py` | 英文 snake_case 键；统一 `performance_report` 与 `sharpe_geometric`；`expected_max_sr` n≤1→0；`correct()` 支持 `skew`/`kurt` 与 `n_ok < 2` 防护；迁移 `test_interview.py` 3 函数（7 用例） |
| **S3** | `data/{sources/,adjust,lake,panel,quality,snapshot,universe,importers/qtc}.py` | `utils/data.py`、`phase-01/*`、`factor_data.py`、`mini_quant/data/panel_source.py` | Sina 等比后复权唯一合法；东财拒收 `adjust!=""`；CAS Parquet（`daily/{symbol}/{yyyy}.parquet`，含 `symbol`、`trade_date` 列）+ DuckDB 视图 `daily`/`adj_factor`/`daily_adj`；批量原子 `HEAD.json`；迁移 phase-01 全部 18 函数（23 用例） |
| **S4** | `quant/factors/{registry,pit,builtin,preprocess,diagnostics,engine}.py` | `mini_quant/factors/*`、`factor_tools.py` | 去全局注册表单例；迁移 `test_factor_registry.py`（10 函数 / 13 用例） |
| **S5** | `quant/dsl/{grammar,evaluate,lookahead,canonical,fields,compile}.py` | `phase-10/factor_dsl.py`、`ai_tools.daily_fields` | `strict_inf=True` 默认值 + `False` 兼容 golden；`lookahead_scan`（`[cut-lookback-n_check:cut]`）；`canonical_hash`（C1–C11 含除法与 `-0.0`）；`compile_to_factor`；hypothesis 性质测试 |
| **S6** | `quant/models/{zoo,gbdt,rolling}.py`、`quant/portfolio/{construct,orders,optimize}.py`、`quant/backtest/{monthly,vectorized,factor_bt,capacity,metrics}.py`、`quant/research/{splits,timing,context,study,trial_log}.py` | `mini_quant/{models,portfolio,backtest,research}`、`phase-9/ml_tools.py`、`portfolio_utils.py`、`bt_core.py` | hgb `early_stopping=False`；LightGBM→HGB 降级；`SampleSplit`（IS/embargo/HOLDOUT/RESERVED/FORWARD）；`run_grid`/`run_study` 严控 IS（超界抛 `SealedWindowError`）；迁移 `test_orders.py`（12 函数） |
| **S7** | `trading/{models,contracts,engine,events,gateway,oms,positions,risk,persistence,recovery,sessions,monitor,system}.py`、`trading/gateways/{mock_exchange,paper}.py` | `phase-13/mini_trader/*` | 注入 `Clock` 与 `CostModel`；`RiskEngine.resume(reconciled_ok=True)`；`EventLogContract`（JSONL + SQLite）；迁移 mini_trader 全部 45 函数（59 用例） |
| **S8** | `pipeline/{contracts,daily,executor,health,strategy_version}.py` | `mini_quant/{pipeline,execution/executor,monitor/health}` | `DailyPipeline` 保持 5 步兼容 golden；`PipelineStore` Protocol + `InMemoryPipelineStore`；`run_daily()` 组装 6 execute + 7 reconcile；迁移 `test_pipeline.py`（11 函数） |
| **S9** | `cli/data.py`、`cli/backtest.py` + `tests/golden/` | — | `ap data import-qtc|status|snapshot`、`ap backtest run`（含信任边界与 `SealedWindowError`）；golden-synth 与 golden-qtc（`AP_REQUIRE_GOLDEN=1`，误差 ≤ 1e-8） |

---

## 验收标准

1. `make check`（`ruff`、`mypy`、`lint-imports` 10 条契约、全部 unit 测试）通过，无任何 `sys.path` hack；
2. `AP_REQUIRE_GOLDEN=1 AP_OFFLINE=1 uv run pytest tests/unit tests/golden` 全部通过（迁移 99 个 qtc 测试函数 / 125+ 用例 + 新增单测 + golden 对拍）；
3. 冒烟验证：`ap data import-qtc --src ../qtc/data/cache`、`ap data status --json`、`ap data snapshot --json`、`ap backtest run -c configs/strategy.yaml --json` 全部通过。
