# AlphaPilot 开发命令。依赖从清华镜像安装（见 pyproject.toml 的 [[tool.uv.index]]）。
# 注意：命令行必须以 Tab 开头。
.PHONY: help setup fmt lint typecheck imports test check up down migrate itest web-gen web-test web-build
.DEFAULT_GOAL := help

help: ## 列出可用命令
	@awk -F':.*## ' '/^[a-z]+:.*## /{printf "%-12s%s\n", $$1, $$2}' $(MAKEFILE_LIST)

setup: ## 安装全部依赖（含 dev 组）
	uv sync --all-groups

fmt: ## 自动修复 lint 问题并格式化
	uv run ruff check --fix .
	uv run ruff format .

lint: ## ruff 检查与格式检查
	uv run ruff check .
	uv run ruff format --check .

typecheck: ## mypy（core、quant、tools 为 strict）
	uv run mypy

imports: ## 依赖方向（architecture.md §5.2）
	uv run lint-imports

test: ## 默认测试集：不含 integration 与 live_llm
	AP_OFFLINE=1 uv run pytest -n auto

itest: ## 集成测试（需要 Postgres 16，通过 AP_TEST_DATABASE_URL 或默认本地 Postgres）
	uv run pytest -m integration

migrate: ## 执行 Alembic 数据库迁移并初始化 LangGraph checkpointer
	uv run ap db migrate
	uv run ap db setup-checkpointer

check: lint typecheck imports test ## 完整静态检查与离线测试集

up: ## 启动 Postgres（deploy/compose.yaml）；端口冲突时用 AP_PG_PORT=5433 make up
	docker compose -f deploy/compose.yaml up -d --wait

down: ## 停止 Postgres（保留数据卷）
	docker compose -f deploy/compose.yaml down

web-gen: ## 导出后端 OpenAPI 契约并重新生成前端 TS 类型
	uv run ap serve --export-openapi web/openapi.json
	pnpm -C web gen:api

web-test: ## 前端 TypeScript 类型检查与 Vitest 单测
	pnpm -C web typecheck
	pnpm -C web test

web-build: ## 前端生产构建
	pnpm -C web build
