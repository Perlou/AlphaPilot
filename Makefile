# AlphaPilot 开发命令。依赖从清华镜像安装（见 pyproject.toml 的 [[tool.uv.index]]）。
# 注意：命令行必须以 Tab 开头。
.PHONY: help setup fmt lint typecheck imports test cov-check check up up-stack down up-e2e down-e2e migrate itest openapi web-gen web-test web-build docs-build
.DEFAULT_GOAL := help

help: ## 列出可用命令
	@awk -F':.*## ' '/^[a-z-]+:.*## /{printf "%-14s%s\n", $$1, $$2}' $(MAKEFILE_LIST)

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

cov-check: ## 运行离线测试集并核验核心包覆盖率门槛（core/quant/tools ≥ 85%）
	AP_OFFLINE=1 uv run pytest tests/unit tests/golden tests/agent tests/evals -n auto --cov --cov-branch --cov-report=xml:coverage-unit.xml
	uv run python scripts/check_coverage.py coverage-unit.xml --package core=85 --package quant=85 --package tools=85

itest: ## 集成测试（需要 Postgres 16，通过 AP_TEST_DATABASE_URL 或默认本地 Postgres）
	uv run pytest -m integration

migrate: ## 执行 Alembic 数据库迁移并初始化 LangGraph checkpointer
	uv run ap db migrate
	uv run ap db setup-checkpointer

check: lint typecheck imports test ## 完整静态检查与离线测试集

up: ## 仅启动 Postgres 16（本地开发与 make itest；端口冲突时用 AP_PG_PORT=5433 make up）
	docker compose -f deploy/compose.yaml up -d --wait postgres

up-stack: ## 启动完整生产栈（postgres + migrate + api + worker + web）
	docker compose -f deploy/compose.yaml up -d --build --wait

down: ## 停止 Compose 服务（保留数据卷）
	docker compose -f deploy/compose.yaml down

up-e2e: ## 启动容器化端到端测试栈（Web 暴露于 http://127.0.0.1:8080）
	docker compose -f deploy/compose.yaml -f deploy/compose.e2e.yaml up -d --build --wait

down-e2e: ## 销毁容器化端到端测试栈及临时卷
	docker compose -f deploy/compose.yaml -f deploy/compose.e2e.yaml down -v

openapi: web-gen ## 导出 OpenAPI 契约并重新生成前端 TS 类型（同 web-gen）

web-gen: ## 导出后端 OpenAPI 契约并重新生成前端 TS 类型
	uv run ap serve --export-openapi web/openapi.json
	pnpm -C web gen:api

web-test: ## 前端 TypeScript 类型检查与 Vitest 单测
	pnpm -C web typecheck
	pnpm -C web test

web-build: ## 前端生产构建
	pnpm -C web build

docs-build: ## 严格模式构建 MkDocs 文档站
	uv run mkdocs build --strict
