# M3 · Research Graph（最小闭环）实施计划

> 对应 `ROADMAP.md` M3、`docs/design/llm-router.md`、`docs/design/agents.md`（spec v1.3.2）与 `docs/design/testing-and-evals.md` §3.6 / §5。
> 分支：`feat/m3-research-graph`（基于 `main` `69e3cc7`）。

---

## 1. 目标与验收标准

1. **LLM Router（`src/alphapilot/llm/`，ADR-0005 / ADR-0008）**：
   - `configs/llm.yaml` 与 `LLMConfig`：拒绝已下线模型（`deepseek-chat`、`deepseek-reasoner`）；重写别名（`deepseek-v4-flash` → `deepseek-flash` 并告警）；`AP_LLM_DEFAULT` 与按角色覆盖；`AP_OFFLINE=1` 强制 `cache.mode=readonly` 且不实例化网络 provider。
   - 官方 SDK 适配器（严禁 LangChain ChatModel）：
     - `DeepSeekProvider`（`openai` SDK，直连 `trust_env=False`，显式 `thinking`，带 tools 时全量回传 `reasoning_content`，支持 `json_object` 与 `/beta` `strict_tool`）。
     - `AnthropicProvider`（`anthropic` SDK，不传 `temperature`/`top_p`/`top_k`，支持 `adaptive_thinking` / `budget_thinking` 与 `output_config` 原生结构化输出，thinking blocks 原样回传）。
     - `OllamaProvider`（`openai` SDK，直连，剥离 `<think>…</think>`）。
     - `FakeProvider`（支持 YAML 脚本与按 `(role, step, attempt, provider)` 匹配、故障注入与 `sim: deepseek` 协议约束回归）。
   - `LLMRouter`：`complete_structured`、`complete_text`、`run_tool_loop`（含跨模型历史折叠、空白重试、length 扩容、Pydantic 校验修复、429/5xx/超时/refusal 回退与 5 分钟熔断、400/422 与 `BudgetExceeded` 不回退）。
   - 缓存与计费：`cache_key`（sha256，字节级稳定）与文件缓存（`readwrite`/`readonly`/`off`）；`prices.py`（DeepSeek UTC 高峰/非高峰时段 + 法定节假日近似 + `flat`）；`Accounting`（run/日/回退预算、`report_reserve_usd`）。
   - 实测脚本（供人工触发真实 DeepSeek V4 验证 `json_object` vs `strict_tool` 合法率，不进入 CI）。

2. **Agents 公共能力与 Research Graph（`src/alphapilot/agents/`）**：
   - `core/events.py`：统一 7 种 `agent_events` payload schema（`node_start`、`node_end`、`llm`、`tool`、`interrupt`、`guardrail`、`error`）。
   - `agents/common/`：`NodeDeps`、`ContextBuilder`（白名单 + `research_strict`/`report`/`ops` 泄漏扫描，命中抛 `ContextLeakError`）、`evidence.py`（`IS`/`PSEUDO_OOS`/`TRUE_OOS` + `contamination` 全分支）、`placeholders.py`（占位符语法、FactStore、表格/块生成）、`faithfulness.py`（占位符解析 + `verify_numbers` 兜底 + 必需章节 + 阴性声明句 + `ap://` 溯源链接与 `plain=True`）。
   - `agents/research/`：`ResearchState`、`ResearchCfg`、`build_research_graph(deps, checkpointer)`，完整 11 节点：
     `plan`（有限 ReAct，max_steps=6）→ `code` → `validate` → `evaluate` → `critic`（R0–R5 确定性裁决 + LLM 评语禁数字）→ `gate_holdout`（`interrupt()`）→ `holdout` → `backtest` → `report`（占位符 + 确定性兜底）→ `faithfulness` → `gate_register`（`interrupt()`）→ `register`。
   - 结构性隔离：`gate_holdout` 之后无任何边可回到 `plan` 或 `code`。

3. **CLI 与输出**：
   - `ap research "<goal>" [--interactive] [--llm ...] [--max-trials ...] [--synthetic] [--out outputs/]`：支持终端交互式审批（holdout & register gate），渲染报告并写入 `outputs/<run_id>/report.md` 与 `manifest.json`。

4. **测试与验收**：
   - `tests/unit/llm/`：respx 模拟 openai/anthropic HTTP 层（DeepSeek thinking 不传 temperature、`reasoning_content` 回传、`json_object` prompt 含 "json"、禁用模型拒绝、高峰/非高峰计价、缓存键稳定、readonly `LLMCacheMiss`）。
   - `tests/unit/agents/`：占位符、`render`、faithfulness 每个问题码、`evidence_level` 全分支、`ContextBuilder` 泄漏检测。
   - `tests/agent/`：FakeLLM + `MemorySaver` 完整 Harness，覆盖全部 **10 个场景（A1–A10，含子变体）** + `test_graph_topology.py` + `test_replay_determinism.py`。
   - `make check`（ruff、mypy、lint-imports 10/10 KEPT、unit + golden + agent 测试）全部通过。

---

## 2. 实施步骤

1. 添加 M3 依赖（`openai`、`anthropic`、`langgraph`、`respx`），新增 `configs/llm.yaml`、补充 `configs/research.yaml` 的 critic 阈值与 `core/events.py`。
2. 实现 `src/alphapilot/llm/` 全套模块（`types`、`errors`、`config`、`prices`、`accounting`、`cache`、`strict`、`schemas`、`providers/{base,deepseek,anthropic,ollama}`、`fake`、`router`）。
3. 编写 `tests/unit/llm/`（含 respx HTTP 层测试）并验证通过。
4. 实现 `src/alphapilot/agents/common/`（`evidence`、`placeholders`、`faithfulness`、`context`、`deps`）及 `tests/unit/agents/` 单测。
5. 实现 `src/alphapilot/agents/research/`（`state`、`nodes/*`、`graph`）与内存审批流助手（供 Harness 与 CLI `--interactive` 使用）。
6. 实现 `src/alphapilot/cli/research.py` 并注册 `ap research` 命令。
7. 编写 `tests/agent/`（Harness + A1–A10 + `test_graph_topology.py` + `test_replay_determinism.py`）。
8. 运行全量验收（`make check` + `ap research --llm fake:scripted --synthetic --interactive` 冒烟）、评审、更新 `ROADMAP.md` 与 `README.md`，提交并暂停等待确认（含真实 DeepSeek V4 手动实测指南）。
