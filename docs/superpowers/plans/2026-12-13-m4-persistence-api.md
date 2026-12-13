# M4 · 持久化与服务实施计划

> 分支：`feat/m4-persistence-api` · 基线：`main` (`7fe66cd`) · 日期：2026-12-13
> 对应文档：`docs/design/data-model.md`、`docs/design/api.md`、`docs/architecture.md` §4–§7、`docs/design/testing-and-evals.md` §6、`ROADMAP.md` M4

---

## 1. 目标与验收标准

交付 AlphaPilot 完整的 Postgres 16 持久化层、异步任务队列与 Worker、FastAPI 服务与 SSE 实时事件推送、JWT/API Key 认证与 RBAC，以及服务端 CLI：

1. **数据库与迁移（`src/alphapilot/db/`、`alembic.ini`）**
   - SQLAlchemy 2 ORM 模型（`ap` schema 全表，命名约定与枚举对齐 `data-model.md` §2）
   - Alembic 初始迁移（`ap` / `lg` schema、`pgcrypto` + `citext` 扩展、全表与外键、只追加触发器 `forbid_mutation`、`trials_holdout_once`、`approvals_gate_once`、`approvals_guard`、`approval_items_guard`、`factors_transition`、`audit_payload` + `audit_chain` 哈希链触发器、`ap.expire_approval` `SECURITY DEFINER` 函数、`notify_run_events`/`notify_run_status`、`ap.ledger_is` 视图、seed 默认 `app_settings`、DB 角色 `ap_app`/`ap_tools`/`ap_readonly` 与列级权限收紧）
   - `PgLedger`（实现 `tools.ledger.TrialLedger`，`trial_reservations` + advisory lock）、`PgApprovalReader`（无 `decide()`，严守 G4/R10）、`PgFactorRepo`、`PgBacktestRepo`、`PgEventSink`、`PgAuditSink`、`PgAccountingStore`、`PgJobQueue`、`EventHub`（`psycopg` 独立 `LISTEN` 连接）
2. **LangGraph Checkpointer（`src/alphapilot/services/checkpointer.py`）**
   - 位于 `services/`（满足 import-linter `R8`：`db` 不直接依赖 `langgraph`），使用 `AsyncPostgresSaver` + `lg` schema，`setup_checkpointer()` 幂等初始化
3. **应用服务与认证（`src/alphapilot/services/`）**
   - `auth.py`：Argon2id 密码哈希、HS256 JWT（支持 `AP_JWT_KEYS` 多密钥轮换 + `kid` + `ver` + `revoked_tokens`）、API Key（`ap_<prefix8>_<secret32>` + sha256）、RBAC（`researcher < approver < admin`）
   - `approvals_pg.py`：`PgApprovalService`（`decide()` 强校验 `If-Match` 428/412、角色、理由、`hard_fail` 409、`self_approved` 标记、register 未选中候选转 `rejected`、审计日志、投递 `research.resume` + `NOTIFY`；`expire()` 走 `ap.expire_approval`）
   - `runs.py`：创建 run（校验模型、日预算、单事务写 `research_runs` + `jobs` + `audit_log` + `NOTIFY`）、详情/列表/trials（HOLDOUT 脱敏 + `X-Redacted: holdout`）、报告、单事务 `cancel()`（所有 pending 审批置 `expired` + `system:cancel`，不投递 resume）
   - `factors.py` / `backtests.py` / `llm_usage.py` / `admin.py` / `idempotency.py` / `audit.py`
4. **Worker 与任务队列（`src/alphapilot/worker/`）**
   - `runner.py`：`LISTEN jobs_new` + 5s 轮询兜底、`FOR UPDATE SKIP LOCKED` 领取、并发与按 kind 上限、10s 心跳与租约丢失取消、指数退避重试、SIGTERM 优雅关闭 CAS 归还
   - `handlers.py`：`research.start` / `research.resume`（驱动 `build_research_graph` + `AsyncPostgresSaver` + `PgStores`、检测 `interrupt` 更新 `awaiting_approval`、写入 `research_reports`、处理终态与 `cancel_requested`）
   - `reaper.py`：回收超时心跳的 `running` 任务、清理过期预留、扫描并过期超时 `pending` 审批
5. **FastAPI 薄适配层与 SSE（`src/alphapilot/api/`，严守 `R9`）**
   - `app.py` / `errors.py` / `middleware.py` / `deps.py`：RFC 9457 `application/problem+json`、`X-Request-ID`、Cookie 双重提交 CSRF（`ap_csrf` / `X-CSRF-Token`）、Rate Limit、Prometheus 指标
   - 路由：`health`（`/healthz`、`/readyz`、`/metrics`）、`auth`（login/refresh/logout/me/api-keys）、`runs`（含 SSE `GET /api/v1/runs/{id}/events` 支持 `Last-Event-ID` 补发与终态 204）、`approvals`、`factors`、`backtests`、`llm`、`admin`（users/jobs/settings/audit/verify）、`notifications`（SSE）
6. **CLI（`src/alphapilot/cli/`）**
   - `ap serve`、`ap worker`、`ap review list|show|approve|reject`、`ap user create`、`ap apikey create`、`ap db migrate|current|setup-checkpointer`、`ap audit verify`、`ap runs list|show|tail|cancel`
7. **测试与验收**
   - `pyproject.toml` 新增 `R8` 架构契约；`Makefile` 新增 `migrate` 与 `itest`
   - 单元测试覆盖认证/JWT 轮换/API Key/CSRF/游标编码/RFC 9457/离线审计链校验/API 路由权限与状态码
   - 真实 Postgres 16 集成测试（`tests/integration/`，覆盖 I1–I6、I11、I14、I16）+ 端到端闭环「登录 → 创建 run → SSE → 审批 → 恢复 → 因子 approved → audit verify」
   - `make check`（lint / typecheck / imports / unit+golden+agent tests）与 `make itest` 全绿

---

## 2. 架构约束核对

- **L0 分层**：`cli` → `api | worker | mcp` → `services | evals` → `db` → `agents | pipeline` → `tools | llm` → `trading | data` → `quant` → `core`
- **R8**：`alphapilot.db` 禁止直接依赖 `alphapilot.agents.*.graph`、`quant`、`data`、`trading`、`langgraph`、`fastapi`、`openai`、`anthropic`（`allow_indirect_imports = true`）
- **R9**：`alphapilot.api` 禁止直接依赖 `agents`、`pipeline`、`tools`、`llm`、`quant`、`data`、`trading`、`openai`、`anthropic`、`langgraph`（`allow_indirect_imports = true`）
- **R10**：仅 `services/approvals*.py` 允许定义/调用 `decide()`；`tools/`、`agents/`、`mcp/` 绝对禁止
- **NodeDeps 兼容性**：将 `NodeDeps.stores` 抽象为 `StoresBundle` 协议，并在 `ApprovalReader` 增加仅限 `pending` 状态的 `update_pending_payload()`（仅写 `payload` 列，不触碰审批决策列），确保 M3 `InMemoryStores` 与 M4 `PgStores` 零改动共用同一套 Research Graph

---

## 3. 执行顺序

1. 依赖安装（`sqlalchemy[asyncio]`、`psycopg[binary,pool]`、`alembic`、`fastapi`、`uvicorn[standard]`、`pyjwt`、`argon2-cffi`、`langgraph-checkpoint-postgres`、`prometheus-client`）、更新 `pyproject.toml`（加 `R8`）、`Makefile`（加 `migrate`/`itest`）、`core/settings.py`、`agents/common/deps.py`、`tools/context.py`
2. 数据库层：`db/{engine,models,audit,ledger,repos,llm_store,event_hub,stores}.py` + `alembic.ini` + `db/migrations/{env.py,versions/0001_initial_schema.py}`
3. 应用服务层：`services/{auth,checkpointer,idempotency,audit,approvals_pg,runs,factors,backtests,llm_usage,admin}.py`
4. Worker 层：`worker/{runner,handlers,reaper}.py`
5. FastAPI 层：`api/{errors,deps,middleware,app,export_openapi}.py` + `api/routes/{health,auth,runs,approvals,factors,backtests,llm,admin,notifications}.py`
6. CLI 层：`cli/{serve,worker,review,admin}.py` 并注册至 `cli/main.py`
7. 单元测试 + 真实 Postgres 16 集成测试 + E2E 闭环验证 + 代码评审与 Honesty Charter 核查 + 更新 `ROADMAP.md` / `README.md`
