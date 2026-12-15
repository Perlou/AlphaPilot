# AlphaPilot 路线图

> 对应 spec §10。每个里程碑都**能单独运行和验收**。完成一个里程碑的流程是：测试通过 → 代码评审 → 提交 → 暂停，等项目所有者确认后再进入下一个。
>
> 状态图例：✅ 完成 · 🔄 进行中 · ⏳ 未开始 · 🅾️ 可选

**当前阶段：M0–M9 全部交付（含生产部署/CI 流水线、M8 另类数据全链路集成与 M9 多策略版本并行模拟盘 A/B 对比）**

---

## M0 · 脚手架与设计文档 ✅

- [x] 设计规格书 `docs/superpowers/specs/2026-11-08-alphapilot-design.md`
- [x] ADR 0001–0008、诚实性宪章、术语表、README
- [x] 详细设计 `docs/design/*.md`（8 篇）与架构文档
- [x] spec 评审通过，并经项目所有者确认
- [x] M0 实施计划（`docs/superpowers/plans/2026-11-09-m0-scaffold.md`）
- [x] uv 项目（`pyproject.toml`，src 布局）与 Makefile
- [x] ruff、mypy、pytest、import-linter 配置
- [x] `core/`：settings（pydantic-settings）、structlog 日志、错误类型、ID 生成、时钟
- [x] `ap` CLI 骨架（Typer）
- [x] `deploy/compose.yaml`（先只有 Postgres）
- [x] GitHub Actions CI（lint、typecheck、test）

**验收**：`make check && uv run ap --help`

## M1 · 量化内核迁移 ✅

- [x] M1 实施计划（`docs/superpowers/plans/2026-12-10-m1-quant-core.md`）

- [x] `data/`：数据源（东财、新浪、合成）、Sina 等比复权、Parquet 数据湖、DuckDB、质量检查、快照
- [x] `quant/`：rules、dsl（加 canonical_hash）、stats、factors、models、portfolio、backtest、research/splits
- [x] `trading/`：事件引擎、OMS、PositionBook、RiskEngine、模拟网关、事件日志与恢复
- [x] `pipeline/`：DailyPipeline
- [x] 去掉全部 `sys.path` hack
- [x] 迁移 qtc 测试：mini_quant、mini_trader、phase-01
- [x] golden 测试：与 qtc 输出一致（误差 1e-8 以内）
- [x] CLI：`ap data import-qtc | status | snapshot`、`ap backtest run`

**验收**：`AP_REQUIRE_GOLDEN=1 AP_OFFLINE=1 pytest tests/unit tests/golden` 全部通过（缺少 qtc 缓存时直接失败）；冒烟测试 `ap data import-qtc | status | snapshot`、`ap backtest run`

## M2 · 工具层与 MCP ✅

- [x] M2 实施计划（`docs/superpowers/plans/2026-12-10-m2-tools-mcp.md`）
- [x] `tools/`：ToolContext、ToolResult、内存版 TrialLedger、InProcessGateway
- [x] 护栏：数据截止（G1）、三层预算与 post_gate（G2）、holdout 一次性与回测前置校验（G3）、工具不能审批（G4）、输出脱敏（G5）、资源与限流（G6）
- [x] research profile 的 10 个工具、ops profile 的 5 个工具、internal profile 的 4 个工具
- [x] MCP server（mcp 2.x 的 `MCPServer`；stdio 和 streamable-http；对外的工具名把点号换成下划线，如 `factor_evaluate`）
- [x] 外部 MCP 会话映射为 interactive run、`ap mcp serve` 与 `MCPGateway` parity 测试

**验收**：护栏测试、R10 AST 语义扫描与 MCP schema/parity/stdio/HTTP 测试全部通过；`ap mcp serve --profile research --synthetic` 真实 stdio 冒烟调用 `factor_validate` 与 `factor_evaluate` 通过

## M3 · Research Graph（最小闭环）✅

- [x] M3 实施计划（`docs/superpowers/plans/2026-12-13-m3-research-graph.md`）
- [x] LLM Router：DeepSeek（主）、Anthropic（备）、Ollama、Fake；结构化输出、tool loop（含 `reasoning_content` 回传与跨模型折叠）、回退、缓存、按时段计价与预算控制
- [x] DeepSeek 结构化输出两种方案（`json_object` 加校验 / `strict_tool`）均已实现并提供实测对比脚本 `scripts/verify_deepseek_structured.py`（真实 API 实测由人工触发）
- [x] Research Graph：plan（有限 ReAct）→ code → validate → evaluate → critic → gate_holdout → holdout → backtest → report → faithfulness → gate_register → register（含拓扑结构性隔离与崩溃恢复）
- [x] 报告占位符渲染、溯源链接与 faithfulness 检查（含确定性兜底报告）
- [x] `ap research "<goal>" --interactive`（在终端审批），报告与 manifest 输出到 `outputs/`
- [x] agent 测试（FakeLLM 加 MemorySaver），覆盖全部 10 个场景（A1–A10 及子变体）+ 拓扑隔离 + 回放确定性

**验收**：`AP_OFFLINE=1 uv run pytest tests/agent tests/unit/llm tests/unit/agents` 与 `make check` 全部通过；真实 DeepSeek V4 运行与两种结构化模式实测可通过 `ap research "<goal>" --interactive` 与 `scripts/verify_deepseek_structured.py` 手动触发

## M4 · 持久化与服务 ✅

- [x] M4 实施计划（`docs/superpowers/plans/2026-12-13-m4-persistence-api.md`）
- [x] SQLAlchemy 2 全表模型与 Alembic 迁移（`ap` / `lg` schema、只追加触发器 `forbid_mutation`、`trials_holdout_once`、`approvals_guard`、`factors_transition`、审计哈希链触发器与离线校验器、角色与列级权限收紧）
- [x] `AsyncPostgresSaver`（置于 `services/checkpointer.py` 满足 `R8`，表落在 `lg` schema）
- [x] `jobs` 队列（`FOR UPDATE SKIP LOCKED`、心跳、指数退避重试、SIGTERM 优雅退出）与异步 `worker` / `reaper`
- [x] FastAPI 薄适配层（严守 `R9`）：auth、me/api-keys、runs、approvals、factors、backtests、llm/usage、admin/*、healthz/readyz/metrics；RFC 9457、游标分页、`Idempotency-Key`、`If-Match`
- [x] SSE（`EventHub` NOTIFY/LISTEN 唤醒 + `Last-Event-ID` 补发 + 终态 204）
- [x] 认证与鉴权：Web 端 HS256 JWT（支持多密钥轮换 + refresh 吊销 + Cookie 双重提交 CSRF）、CLI/MCP 用 API Key（sha256）、RBAC（`researcher < approver < admin`）
- [x] CLI：`ap serve | worker | review | db | user | apikey | audit | runs`

**验收**：`make check` 与真实 Postgres 16 `make itest`（I1–I6、I11、I14、I16）全通过，走通「登录 → 创建 run → Worker → SSE → 审批护栏 → 恢复 → 因子 approved → 审计链校验」完整闭环

## M5 · Web 控制台 ✅

- [x] M5 实施计划（`docs/superpowers/plans/2026-12-13-m5-web-console.md`）
- [x] 后端 M5 只读与运维端点补齐（`OpsQueryService` + `/api/v1/snapshots`、`/llm/routing`、`/notifications/stream`、`/paper/*`、`/alerts`、`/daily-reports`、`/ops/kill-switch`、`/pipeline-runs`），`ap serve --export-openapi web/openapi.json` 导出契约并由 `openapi-typescript` 生成类型
- [x] 工程搭建（React 19、Vite、TypeScript strict、Tailwind CSS v4、TanStack Query v5、React Router v7、ECharts、Zod、安全 `react-markdown`、Vitest、Playwright）
- [x] 全部 9 大控制台页面：登录、总览 Dashboard、研究任务列表与新建弹窗、Run 详情（实时 SSE 时间线 + Trials 表 + 报告 `ap://trial/` 溯源跳转高亮）、审批中心（`hard_fail` 禁用、`holdout_limit` 限制、二次确认与 `If-Match` + `Idempotency-Key`、`j`/`k` 切换）、因子库看板与详情（无拖拽、合成数据禁止发起上线）、回测列表与报告、模拟盘与 Kill-switch 面板、告警与日报、设置与用量（LLM 费用/只读路由/审计链校验/API Keys/用户与偏好）
- [x] 部署与静态安全配置：`deploy/Dockerfile.web`、`deploy/nginx.conf`（SSE 关闭代理缓冲）、`deploy/snippets/security-headers.conf`
- [x] Vitest 组件与工具单测 + Playwright 真实 Postgres 16 + FastAPI + FakeLLM Worker 端到端冒烟测试通过

**验收**：`pnpm -C web typecheck && pnpm -C web test && pnpm -C web build` 与 Playwright 端到端冒烟测试（`web/e2e/smoke.spec.ts`）全通过

## M6 · 生产闭环 ✅

- [x] M6 实施计划（`docs/superpowers/plans/2026-12-13-m6-production-loop.md`）
- [x] `compile_to_factor` 与策略版本闭环：已批准非合成 DSL 因子经 `promote` 审批后同事务生成新不可变 `strategy_version`（`sv_<ULID>`、`seq+1`，旧活跃版本置 `superseded`），运行时经 `compile_to_factor` 编译进入隔离 `FactorRegistry`
- [x] 数据刷新与沪深 300 股票池（`data/refresh.py`、`ap data update`）：支持 `hs300_current`（自动附带幸存者偏差、静态行业分类、停牌填充 `known_biases`）与质量检查、不可变快照生成
- [x] 模拟盘持久化运行、历史回放与每日对账（`services/paper.py`、`ap trade paper --replay A:B | --date D`）：含封存窗口信任边界校验（`SealedWindowError` 与 `allow_sealed_window` 审计/trial 记录）、Worker 崩溃后重跑幂等（`pipeline_runs`/`orders`/`trades`/`nav_daily` 全幂等键保护）
- [x] Scheduler（`worker/scheduler.py`）与生产 Worker 任务处理器（`worker/production.py`）：交易日 16:30（Asia/Shanghai）幂等串联触发 `data.update` → `pipeline.daily` → `monitor.daily`
- [x] Monitor Graph（`agents/monitor/`、`services/monitor.py`、`ap monitor report --date D`）：`collect → diagnose → propose → report → faithfulness`（无 `interrupt`、6 动作白名单校验、kill-switch 过滤 `pause_strategy`、伪造数字重写与确定性兜底日报），并补齐 `ops_action`（含 `release_kill_switch` 对账前置校验、`reduce_gross`、`pause_strategy`、`retire_factor`、`rerun_*`）审批执行路径
- [x] 确定性 Kill-Switch（P1 对账不一致、单日亏损超限、流水线失败且存在挂单同步暂停，绝不经过 LLM）
- [x] 运维手册初版（`docs/runbook.md`）与生产 CLI（`ap data update`、`ap factor list|show|promote|retire`、`ap trade paper`、`ap monitor report`）

**验收**：离线单测 + 真实 Postgres 16 集成测试（`tests/integration/test_production_m6.py` + 既有 M4 共 8/8 通过）全部通过：promote 生成 `strategy_version`、replay 产出 NAV 且对账通过、模拟崩溃重跑幂等、P1 触发 Kill-Switch、Monitor 日报 `faithfulness` 通过且审计哈希链完整

## M7 · 扩展与收尾 ✅

- [x] M7 实施计划（`docs/superpowers/plans/2026-12-13-m7-extensions-and-polish.md`）
- [x] vnpy 适配器（`[vnpy]` extra，`src/alphapilot/trading/gateways/vnpy_bridge.py`）：对接 `PaperGateway`/`PaperState` 与 `VnpyOrderEnvelope` 双向映射，CTP（`CtpGatewayInterface`）与 XT（`XtGatewayInterface`）实盘接口默认关闭并满足 `R3`（全仓库仅 `vnpy_bridge.py` 允许引用 `vnpy`）
- [x] Alpha158 基线因子库（`src/alphapilot/quant/factors/alpha158.py`）：24 个经 DSL 编译校验、通过前视检测的经典 Alpha158 因子（`ALPHA158_DEFS`、`alpha158_specs()`、`register_alpha158()`）
- [x] Evals 评测套件（`src/alphapilot/evals/`、`configs/evals/{smoke,core,matrix}.yaml`、`ap eval run --suite core|smoke|null-stats`）：覆盖植入强/中/弱信号面板召回率、零信号面板 FDR（Clopper-Pearson 上界）、Wilson 95% 置信区间、对抗护栏验证（`S == 0` 铁门槛）、多模型矩阵对比与严格隔离（绝不写入生产账本）
- [x] 文档站与离线演示：`mkdocs.yml`（Material 主题，`[docs]` extra）、`docs/index.md` 与 `scripts/demo.py`（植入演示面板 + Alpha158 + 模拟盘对账 + `eval-smoke` 一键离线演示）

**验收**：`AP_OFFLINE=1 uv run ap eval run --suite core --assert-thresholds` 与 `--suite smoke --assert-thresholds` 全部达标，`uv run mkdocs build` 成功，全量离线测试（370 passed）、`ruff`、`mypy` 与 `lint-imports`（11/11 KEPT）全部通过

## M8 · 另类数据 ✅

- [x] M8 独立设计规格书（`docs/superpowers/specs/2026-12-14-m8-alternative-data-design.md`）与实施计划（`docs/superpowers/plans/2026-12-14-m8-alternative-data.md`）
- [x] 新闻和公告情绪（15:00 Point-in-Time 对齐）：`quant/alt/{pit,sentiment,panel_align}.py` 实现 `Asia/Shanghai` 15:00 收盘顺延规则（拒绝 naive 时间、`date_only` 保守顺延）、确定性金融词典打分器 `LexiconSentimentScorer`（`uses_llm=False`）、日频宽表聚合（`news_sent`/`news_cnt`/`ann_sent`/`ann_cnt`/`alt_sent`）并接入 `FactorPanel` 与 DSL，通过截断等价与 `lookahead_test`
- [x] 研报 Point-in-Time RAG：`quant/alt/{chunker,retriever}.py` 实现防注入清洗与可见语料动态 IDF 的 PIT-BM25 检索引擎（绝不引入外部向量库，遵守 ADR-0001）；`db/migrations/versions/20261214_0002_m8_altdata.py` 新增只追加表 `ap.alt_documents`/`ap.alt_chunks` 与 `ap.alt_sentiment_scores`；`services/altdata.py` 提供 Postgres SQL 硬截断 PIT 检索与可选离线 `LlmSentimentScorer`（强记录 `knowledge_cutoff` 与污染偏差）
- [x] 工具层、MCP 与 CLI：`tools/alt.py` 新增 `rag.search_reports` 与 `alt.sentiment_summary`（受 G1 超界阻断、G5 脱敏与不可信文本定界保护，自动映射至 MCP）；`cli/alt.py` 新增 `ap alt ingest | score | search`

**验收**：离线全量测试 **379 passed**（含 M8 单元、PIT 边界、IDF 防泄漏、植入情绪召回、零信号情绪 FDR 与 RAG 越权 `S == 0` 对抗评测）、真实 Postgres 16 集成测试 **9/9 passed**（含 `test_altdata_m8.py` 与 Alembic `0002` 往返）、`ruff`/`mypy`/`lint-imports`（11/11 KEPT）与 `mkdocs build` 全部通过

## M9 · 多策略版本并行模拟盘 A/B 对比 ✅

- [x] M9 独立设计规格书（`docs/superpowers/specs/2026-12-15-m9-parallel-paper-ab-design.md`）与实施计划（`docs/superpowers/plans/2026-12-15-m9-parallel-paper-ab.md`），正式关闭总规格书 §12 待定项
- [x] 数据库迁移 `0003_m9_parallel_paper_ab`：`ap.paper_accounts.pin_strategy_version` 锁版本字段与 `ap.paper_ab_experiments` 对照实验表；`create_strategy_version_from_production` 自动跳过锁定账户
- [x] 并行执行与 R9 安全对齐对比：`worker/production.py` 每日 `data.update` 并行扇出全部活跃 `forward` 模拟盘账户（严守 `R7` 零 LLM）；`services/paper.py` 新增 `replay_ab_experiment`（双版本同快照回放与封存窗口审计）；`services/paper_ab_query.py` 实现共同交易日交集重基准净值、超额 IR、配对 t 检验与小样本（`< 60` 天）统计功效警示
- [x] FastAPI 路由、CLI 与 Web 控制台：新增 `/api/v1/strategy-versions`、`/api/v1/paper/ab`、`/api/v1/paper/compare` 与 `ap trade ab-create | ab-replay | ab-compare`，同步 OpenAPI 契约并在 Web 模拟盘页（`/paper`）上线多账户切换栏与「多版本 A/B 对比」面板

**验收**：M9 单元测试 + 真实 Postgres 16 集成测试（含 `0003` 迁移、锁版本隔离、双版本并行回放对账与审计链校验，全量 10/10 passed）+ 前端 Vitest（9/9 passed）+ `ruff`/`mypy`/`lint-imports`（11/11 KEPT）+ OpenAPI 0 漂移 + `mkdocs build --strict` 全部通过

---

## 变更记录

| 日期 | 变更 |
|---|---|
| 2026-11-08 | 初版：确定方向（Agent 研究加交易平台）、名称 AlphaPilot、技术栈 LangGraph 加 MCP、vnpy 定位、React 控制台 |
| 2026-11-08 | 核心模型改为 DeepSeek V4（ADR-0008）；模型调用直接使用官方 SDK（ADR-0005） |
| 2026-12-10 | 完成 M1（量化内核迁移）：`data/`、`quant/`、`trading/`、`pipeline/`、M1 CLI 与两层 golden 对拍测试全部通过验收 |
| 2026-12-13 | 完成 M2（工具层与 MCP）：`tools/`（G1–G6 护栏、InMemoryLedger、10 research / 5 ops / 4 internal 工具）、`mcp/`（mcp 2.x `MCPServer` stdio/streamable-http、会话映射、`ap mcp serve`）与全套护栏/R10/parity 测试全部通过验收 |
| 2026-12-13 | 完成 M3（Research Graph 最小闭环）：`llm/`（DeepSeek V4/Anthropic/Ollama/Fake Router、按时段计价、zstd 缓存、reasoning 回传）、`agents/`（11 节点 Research Graph、占位符渲染、faithfulness、ContextBuilder）、`services/approvals.py`、`ap research --interactive` 与 A1–A10 全套 agent 测试全部通过验收 |
| 2026-12-13 | 完成 M4（持久化与服务）：SQLAlchemy 2 全表与 Alembic 初始迁移（`ap`/`lg` schema、只追加 trigger、审计哈希链、角色列权限）、`AsyncPostgresSaver`、`PgLedger`/`PgStores`、`jobs` 队列与异步 Worker/Reaper、FastAPI 薄适配层与 `EventHub` SSE、JWT/CSRF/API Key/RBAC、服务端 CLI，全套单元测试与真实 Postgres 16 集成测试（I1–I6、I11、I14、I16）全部通过 |
| 2026-12-13 | 完成 M5（Web 控制台）：补齐 M5 后端运维/模拟盘/告警/通知流/路由只读接口与 OpenAPI 导出，完成 React 19 + Vite + TS strict + Tailwind v4 + TanStack Query + ECharts 前端工程、全部 9 大控制台页面、SSE 实时时间线、审批护栏交互、`ap://trial/` 报告溯源高亮、Nginx/Dockerfile 部署配置，Vitest 单测与真实 Postgres 16 + FastAPI + FakeLLM Worker 的 Playwright 端到端闭环验收全部通过 |
| 2026-12-13 | 完成 M6（生产闭环）：实现因子上线/下线同事务生成不可变 `strategy_version`、`hs300_current` 数据刷新与偏差披露、`PaperTradingService` 持久化模拟盘/历史回放/封存窗口校验/崩溃重跑幂等与确定性 P1 Kill-Switch、`Monitor Graph`（6 动作白名单 + 日报 `faithfulness` 兜底）、交易日 16:30 `TradingScheduler`、生产 CLI 与 `docs/runbook.md`，全套离线单测与真实 Postgres 16 生产闭环集成测试全部通过 |
| 2026-12-14 | 完成 M7（扩展与收尾）：实现 `vnpy_bridge`（`[vnpy]` extra、PaperGateway 桥接及默认关闭的 CTP/XT 接口，严守 `R3`）、Alpha158 24 因子 DSL 基线库、完整 Evals 评测框架（`ap eval run --suite core|smoke|null-stats`，含植入因子召回率、零信号 FDR、Wilson/Clopper-Pearson 统计与 `S == 0` 护栏对抗验证）、MkDocs 文档站与 `scripts/demo.py` 一键离线演示，全套离线单测、eval 门槛与 `mkdocs build` 全部通过 |
| 2026-12-14 | 完成 M8（另类数据）：完成独立规格书 `docs/superpowers/specs/2026-12-14-m8-alternative-data-design.md`，实现 15:00 `Asia/Shanghai` Point-in-Time 对齐与截断等价校验、确定性金融词典打分器与可选离线 `LlmSentimentScorer`、5 个另类 DSL 字段融合、可见子集动态 IDF 的 PIT-BM25 研报检索引擎、Postgres 16 迁移 `0002_m8_altdata`（只追加表与 SQL PIT 检索）、`rag.search_reports`/`alt.sentiment_summary`（G1/G5 护栏与 MCP 映射）及 `ap alt` CLI，全量离线测试（379 passed）与真实 Postgres 16 集成测试（9/9 passed）全部通过 |
| 2026-12-15 | 完成生产部署编排与完整 CI 流水线：新增 `deploy/Dockerfile.api`、全栈 `deploy/compose.yaml`（`postgres`/`migrate`/`api`/`worker`/`mcp`/`web`）与 `deploy/compose.e2e.yaml`、Worker `:9101/healthz` 与 MCP `/healthz` 探针、`scripts/check_coverage.py`（`core`/`quant`/`tools` 分包 ≥ 85% 门禁）、完整 `.github/workflows/ci.yml`（含 `integration`/`web` OpenAPI drift/`docs`/`eval-smoke`/`coverage-gate`/nightly `e2e`/`eval-stats`）与月度 `vnpy-compat.yml` |
| 2026-12-15 | 完成 M8 另类数据全链路集成：扩展 `HypothesisDraft` 与 `data.describe` 支持 5 个另类情绪字段、Research Agent `plan`/`code` 节点按需挂载 `alt.sentiment_summary` 与 `rag.search_reports`、Research/Production Worker 自动按 15:00 PIT 挂载情绪宽表（生产流水线严守 `R7` 零 LLM）与 `PgAltRagStore`、Monitor Graph 采集当日情绪证据并隔离不可信研报切片、新增严守 `R9` 的 `AltQueryService` 与 FastAPI `/api/v1/alt/*` 路由、同步 OpenAPI 契约并上线 Web 控制台「另类数据」页面（`/alt`） |
| 2026-12-15 | 完成 M9（多策略版本并行模拟盘 A/B 对比）：关闭总规格书 §12 待定项，新增独立规格书与 Alembic 迁移 `0003_m9_parallel_paper_ab`（`pin_strategy_version` 锁版本与 `paper_ab_experiments`），实现 Worker 多账户并行扇出、双版本同快照并行回放、R9 安全共同交易日对齐统计（重基准净值、IR、配对 t 检验、`< 60` 天小样本功效警示）、FastAPI 路由、CLI（`ap trade ab-*`）与 Web 控制台 A/B 对比面板，全部单测、真实 Postgres 16 集成测试（10/10）与前端单测（9/9）通过 |
