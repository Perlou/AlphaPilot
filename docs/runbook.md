# AlphaPilot 生产运维手册（Runbook · 初版）

> 适用阶段：M6 生产闭环（单机 Postgres 16 + FastAPI + Worker/Scheduler + React Web 控制台）。

## 1. 服务启动与日常巡检

### 1.1 容器化全栈启动（生产推荐）
```bash
# 1. 准备 .env（设置强随机 AP_JWT_KEYS、POSTGRES_PASSWORD、DEEPSEEK_API_KEY 等）
cp .env.example .env

# 2. 构建并启动完整栈（postgres → migrate → api / worker → web）
make up-stack

# 3. 可选：同时启用 MCP Streamable-HTTP 服务（需在 .env 配置 AP_API_KEY）
docker compose -f deploy/compose.yaml --profile mcp up -d --build --wait
```

### 1.2 本地开发模式
```bash
# 1. 启动 Postgres 16 并确认迁移到最新
make up && make migrate

# 2. 启动 API 服务（默认 127.0.0.1:8000）
uv run ap serve

# 3. 启动异步 Worker（默认同时开启 Reaper、16:30 调度器及 :9101/healthz 探针）
uv run ap worker --concurrency 4

# 4. 启动 Web 控制台（开发环境）或使用 deploy/Dockerfile.web + nginx
pnpm -C web dev
```

健康与就绪检查：
- API：`GET http://127.0.0.1:8000/healthz`（进程存活）、`GET /readyz`（Postgres 连通性与 Schema 就绪）、`GET /metrics`（Prometheus 指标，Nginx 禁止公网访问）。
- Worker：`GET http://127.0.0.1:9101/healthz`（主循环心跳 ≤ 30s 且 DB 可达）、`GET http://127.0.0.1:9101/metrics`。
- MCP HTTP：`GET http://127.0.0.1:8765/healthz`（免鉴权只读探针；其余 `/mcp` 路由强制 API Key 鉴权）。
- 审计链完整性校验：`uv run ap audit verify` 或在 Web 控制台「设置与用量 → 审计日志哈希链校验」点击「立即校验」。

## 2. 每日 16:30 自动化闭环与手动补跑

每个 A 股交易日上海时间 **16:30**，`TradingScheduler` 幂等投递串联任务（`unique_key = data.update:<YYYY-MM-DD>:sched`）：
1. **`data.update`**：增量刷新 `hs300_current` 行情与基准，做质量校验并生成不可变快照 `snap_<ULID>`（附带 `known_biases`）。
2. **`pipeline.daily`**：加载当前 `status='active'` 的 `strategy_version`（经 `compile_to_factor` 编译已批准生产 DSL 因子）执行 7 步每日流程（信号 → 组合 → 调仓订单 → PaperExecutor 撮合 → 持仓/资金对账 → `nav_daily`）。
3. **`monitor.daily`**：运行 Monitor Graph，采集 `nav` / `positions` / `reconcile` / `exec` / `alert` / `killswitch` 证据，产出通过 `faithfulness` 校验的日报，并将合法白名单运维建议写入 `approvals(kind='ops_action', status='pending')`。

手动补跑命令：
```bash
export AP_LOCAL_USER=admin
uv run ap data update --universe hs300_current --end 2026-12-13
uv run ap trade paper --date 2026-12-13 --account paper-main
uv run ap monitor report --date 2026-12-13 --account paper-main
```

## 3. Kill-Switch 触发与解除 SOP（关键）

### 3.1 自动触发（确定性 P1，绝不经过 LLM）
以下任一事件发生时，系统立即同步写入 P1 告警并调用 `ap.engage_kill_switch('global', ...)` 暂停所有后续交易：
- 每日收盘持仓或现金对账不一致（`reconciled = false`）；
- 模拟盘单日亏损触及或超过熔断阈值（默认 `-5%`）；
- 每日调仓流水线失败且账户存在未终结活跃挂单。

### 3.2 排查与解除步骤
1. 在 Web 控制台「模拟盘」或「告警与日报」页核查触发原因与 `recon_diffs` 明细；
2. 定位并修复数据/持仓/费用差异，补跑并确认最新一日 `ap.nav_daily.reconciled = true`；
3. **管理员（`admin`）**在「模拟盘」页点击「申请解除暂停」（创建 `ops_action: release_kill_switch` 审批单）；
4. **管理员**在「审批中心」复核并批准该审批单（系统强制校验最新对账通过后才允许解除，并写入审计哈希链）。

> **红线**：Monitor Agent 永远不会也不能提议 `release_kill_switch`；`ap_tools` 数据库角色禁止更新 `kill_switch_state`。

## 4. Worker 崩溃与任务重入处理
- `WorkerRunner` 对每个运行中任务每 10s 续约心跳；若 Worker 被 `SIGKILL` 意外中止，`ReaperService` 会在租约超时后自动回收任务并按指数退避重入队列。
- `pipeline.daily` 对 `(account_id, trade_date)`、`orders.client_order_id`、`trades(account_id, trade_id)` 全部采用幂等键保护：
  - 若当日流水线已 `succeeded`，重跑直接幂等返回，**不会重复下单或篡改净值**；
  - 若崩溃发生在中途，重跑自动回到前一日对账状态并以相同确定性幂等键完成写入。

## 5. 因子上线 / 下线与策略版本切换
- 仅 `status='approved'` 且 `is_synthetic=false` 的因子允许发起上线（`ap factor promote <name>` 或 Web 因子库）。
- 审批通过后，在**同一数据库事务**内将因子置为 `production`，并将旧活跃 `strategy_version` 置为 `superseded`，原子创建新不可变版本 `sv_<ULID>`（`seq + 1`）并切换活跃模拟盘账户指向，自下一交易日生效。

## 6. 数据库备份与灾难恢复
```bash
# 每日逻辑备份（建议 cron 每日 03:00 执行，保留 30 天）
pg_dump --format=custom --schema=ap --schema=lg "$DATABASE_URL" -f "backups/alphapilot_$(date +%F).dump"

# 恢复到全新数据库
pg_restore --clean --if-exists --dbname="$TARGET_DATABASE_URL" backups/alphapilot_2026-12-13.dump
uv run ap audit verify
```
