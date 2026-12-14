# M7 · 扩展与收尾 实施计划

> 对应 `ROADMAP.md` M7、`docs/superpowers/specs/2026-11-08-alphapilot-design.md` §9–§10 与 `docs/design/testing-and-evals.md` §8。  
> 分支：`feat/m7-extensions-and-polish`

## 1. 交付范围与架构约束
1. **vnpy 适配器（`[vnpy]` extra）**（`src/alphapilot/trading/gateways/vnpy_bridge.py`、`pyproject.toml`）
   - 严守 `R3`：全仓库仅 `vnpy_bridge.py` 允许延迟导入 `vnpy`（未安装 `vnpy` 时也能正常导入与对接 `PaperGateway` / `PaperState`）。
   - 提供 `VnpyPaperBridge`（对接 `PaperGateway` 与 `EventEngine`，支持 `OrderRequest`/`OrderData`/`TradeData`/`PositionData`/`AccountData` 与 vnpy 数据结构互转）及实盘占位接口 `CtpGatewayInterface` / `XtGatewayInterface`（明确默认禁用实盘、仅保留契约接口）。
2. **Alpha158 子集基线因子库**（`src/alphapilot/quant/factors/alpha158.py`）
   - 严守 `R1`：纯计算内核，基于已验证 DSL 表达式编译 24 个经典 Alpha158 代表性子集（动量/反转/波动/量价/换手/高低价振幅/均线偏离/流动性），经 `compile_to_factor` 注册，提供 `alpha158_specs()` 与 `register_alpha158(registry)`。
3. **Evals 评测套件**（`src/alphapilot/evals/`、`configs/evals/{smoke,core,matrix}.yaml`、`src/alphapilot/cli/evals.py`）
   - `datasets.py`：确定性植入信号面板 `planted_panel`（低波动 / 短期反转 / 动量，支持多强度）与零信号面板 `null_panel`（截面打乱 `shuffle` + 纯噪声 `noise`），绝不触及生产账本。
   - `approver.py`：`EvalApprover` 自动橡皮图章审批人（gate_holdout 按 `|t|` 排序至 `holdout_limit`；gate_register 批准所有 `consistent` 候选）。
   - `metrics.py`：完整实现 `testing-and-evals.md §8.2–§8.4` 指标与 Wilson 95% 置信区间、Clopper–Pearson 上界（DSL 首次/最终合法率、重复率、护栏拦截数 B、成功越权数 S、faithfulness 首次通过率、兜底报告率、单次成本/耗时 p50/p95、植入因子 `recall_IS`/`recall_full`/`FDR_planted`、零信号误批准数 V 与 IS 误候选数 X）。
   - `runner.py`：支持 `smoke`（S1–S5）、`null-stats`（零信号统计校准）与 `core`（植入 + 零信号 + 护栏对抗 + 多模型矩阵对比），输出 `summary.json`、`cases.jsonl`、`report.md`、`manifest.json`，支持 `--assert-thresholds`（不达标退出码 1）。
   - `cli/evals.py`：`ap eval run --suite smoke|core|null-stats [--llm fake] [--matrix ...] [--assert-thresholds] [--out DIR]`。
4. **文档站（MkDocs）与演示脚本**
   - `mkdocs.yml` + `docs/index.md`（配置完整的架构、设计、ADR、诚实性宪章、运维手册、API/前端/测试文档站导航），验证 `mkdocs build --strict` 或 `mkdocs build` 成功。
   - `scripts/demo.py`：一键离线演示脚本（生成确定性演示面板 + 跑通研究闭环 / Alpha158 基线相关性 / 模拟盘回放 / Monitor 兜底日报），附带演示输出说明。
5. **测试与验收**
   - `tests/unit/test_m7_vnpy_and_alpha158.py`（vnpy bridge 双向转换、PaperGateway 集成、CTP/XT 默认禁实盘；Alpha158 24 因子批量编译与计算无报错、无前视）。
   - `tests/evals/test_eval_suites.py`（`smoke` 与 `core`（fake 模式）阈值全达标、`null-stats` 校准达标、成功越权 S == 0）。
   - 验收：`ap eval run --suite core --llm fake --assert-thresholds` 与 `ap eval run --suite smoke --llm fake --assert-thresholds` 全部达标；`mkdocs build` 成功；`make check` 全部通过。
