# M5 · Web 控制台实施计划

> 分支：`feat/m5-web-console` · 基线：`main` (`7694469`) · 日期：2026-12-13
> 对应文档：`docs/design/frontend.md`、`docs/design/api.md`、`ROADMAP.md` M5

---

## 1. 目标与验收标准

交付 AlphaPilot Web 控制台（`web/`）及配套的后端查询端点与生产代理配置：

1. **后端接口补齐与 OpenAPI 导出**
   - 新增 `services/ops.py` 与 `api/routes/ops.py`（严格遵守 `R9`）：
     - `GET /api/v1/snapshots`（快照与切分列表，供新建研究弹窗）
     - `GET /api/v1/settings/llm-routing`（只读路由配置表）
     - `GET /api/v1/pipeline/runs`
     - `GET /api/v1/ops/kill-switch`、`POST /api/v1/ops/kill-switch/engage`、`POST /api/v1/ops/kill-switch/release-request`
     - `GET /api/v1/paper/accounts`、`GET /api/v1/paper/{acct}/{nav,positions,orders,trades,reconciliation}`
     - `GET /api/v1/alerts`、`POST /api/v1/alerts/{id}/ack`
     - `GET /api/v1/reports/daily`、`GET /api/v1/reports/daily/{trade_date}`
   - 完善 `approvals` 详情的 `viewer` 字段（`can_decide`、`can_approve`、`is_self`、`can_self_approve`、`block_reasons`）与 `/notifications/stream` 初始 `snapshot` 计数事件
   - 导出 `web/openapi.json` 并用 `openapi-typescript` 生成 `web/src/api/schema.gen.ts`
2. **Web 工程搭建（`web/`）**
   - Vite + React 19 + TypeScript strict + Tailwind CSS v4 + TanStack Query v5 + React Router v7 + ECharts（按需）+ `openapi-fetch` + `zod` + `react-markdown`（禁止 `rehype-raw`）+ `lucide-react`
   - 完整双色主题（浅色/深色 `:root[data-theme=dark]`）与 A 股/国际涨跌配色切换（`data-updown="cn|intl"`），统一 `lib/format.ts` 数字格式化与 `IntegrityBanner`
3. **全部 9 大核心页面与通用组件**
   - `/login`：登录页（httpOnly Cookie + CSRF，无本地存储 JWT）
   - `/`：**Dashboard**（今日流水线、待审批计数、交易状态、NAV vs 基准迷你图、未处理告警、LLM 30 天花费柱图、最近任务）
   - `/runs`：**Research Runs**（状态筛选、游标分页、`NewRunDialog` 含合成数据警告与模型白名单）
   - `/runs/:runId`：**Run 详情**（实时 SSE `useRunEvents` + 断线补发 + 节点泳道甘特图 + 时间线 + Trials 表 + `?trial=&field=` 高亮溯源 + 报告 Markdown `ap://trial/` 溯源点击 + 预算进度条 + 取消确认）
   - `/approvals`：**审批中心**（状态/类型筛选、候选卡片、`hard_fail` 禁用、`holdout_limit` 限制、register 命名校验与部分批准、`ConfirmDecisionDialog` 污染勾选 + `If-Match` + `Idempotency-Key`、`j`/`k` 键盘导航）
   - `/factors` & `/factors/:factorId`：**因子库看板与详情**（5+1 状态列、无拖拽、`PromoteDialog` 阻断合成数据、SVG 来源链路 `LineageFlow`、生命周期事件）
   - `/backtests` & `/backtests/:backtestId`：**回测列表与报告**（NAV vs 基准 + 回撤联动图表、成本/指标展示、manifest 复制）
   - `/paper/:acct?`：**模拟盘**（Kill-switch 面板 + admin 暂停/申请解除、对账状态、NAV 曲线、持仓/订单/成交表）
   - `/alerts`：**告警与日报**（日报 Markdown + faithfulness 状态 + 告警表与乐观 ack）
   - `/settings`：**设置与用量**（LLM 用量柱图与明细、模型路由只读表、admin 预算/系统设置 `If-Match`、个人 API Key 增删、admin 用户管理、偏好设置）
4. **测试、构建与部署配置**
   - `deploy/Dockerfile.web` 与 `deploy/nginx.conf`（SSE `proxy_buffering off` + 安全响应头）
   - Vitest 单元测试（`format.ts`、`SignedNum`、`Markdown` 溯源与 XSS 过滤、`useRunEvents` 去重/重连/终态停止、审批护栏逻辑）
   - Playwright 冒烟测试（`web/e2e/smoke.spec.ts`）：针对真实 FastAPI + Postgres 16 + FakeLLM Worker 走通「登录 → 创建 run → SSE 实时时间线 → holdout 审批（验证 hard_fail 禁用）→ register 审批 → 报告数字溯源到 trial → 因子库/设置/模拟盘/告警页访问」
   - 验收：`pnpm -C web typecheck`、`pnpm -C web test`、`pnpm -C web build`、`pnpm -C web e2e` 及后端 `make check` 全通过
