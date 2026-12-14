# AlphaPilot · 阿尔法领航员

> **AI Agent 驱动、由人类把关的 A 股量化研究与交易平台**  
> Agent 当副驾驶负责研究，人当机长做决策。每个数字都由代码算出、可以溯源；每个会影响资金的决定都要经过人工审批。

## 快速导航

- **[诚实性宪章](honesty-charter.md)**：8 条强制执行的量化研究诚实性底线（知识污染披露、全局多重检验、Holdout 一次性使用、数字忠实性、合成数据禁上线等）。
- **[系统架构](architecture.md)**：分层依赖契约（`L0` 与 `R1`–`R10`）、C4 视图与单机部署拓扑。
- **[权威设计规格书](superpowers/specs/2026-11-08-alphapilot-design.md)**：系统唯一权威设计来源。
- **[生产运维手册 (Runbook)](runbook.md)**：服务启停、16:30 每日闭环、Kill-Switch 触发与解除 SOP、灾难恢复。
- **[测试与评测体系](design/testing-and-evals.md)**：单元测试、golden 对照、Agent 场景、Postgres 集成测试、Playwright E2E 与 `ap eval run`。

## 5 分钟离线体验

```bash
# 1. 运行一键离线演示（合成植入面板 + Alpha158 基线 + 模拟盘对账 + 评测冒烟）
AP_OFFLINE=1 uv run python scripts/demo.py

# 2. 运行评测套件并校验门槛
AP_OFFLINE=1 uv run ap eval run --suite core --assert-thresholds

# 3. 启动完整本地服务与 Web 控制台
make up && make migrate
uv run ap serve & uv run ap worker & pnpm -C web dev
```
