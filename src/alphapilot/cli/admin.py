"""数据库迁移、用户/API Key、审计校验与任务管理 CLI（api.md §6）。"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Annotated

import typer
from alembic import command as alembic_cmd
from alembic.config import Config as AlembicConfig
from sqlalchemy import text

from alphapilot.core.errors import AlphaPilotError
from alphapilot.core.settings import get_settings
from alphapilot.db.audit import verify_audit_chain_sync
from alphapilot.db.engine import (
    create_async_engine_ap,
    create_sync_engine,
    make_async_session_factory,
    make_sync_session_factory,
    to_sqlalchemy_dsn,
)
from alphapilot.services.auth import AuthService, Principal, RoleName
from alphapilot.services.checkpointer import setup_checkpointer
from alphapilot.services.runs import RunsService

db_app = typer.Typer(help="数据库迁移与 Checkpointer 管理。", no_args_is_help=True)
user_app = typer.Typer(help="用户账号管理。", no_args_is_help=True)
apikey_app = typer.Typer(help="API Key 管理。", no_args_is_help=True)
audit_app = typer.Typer(help="审计日志哈希链校验。", no_args_is_help=True)
runs_app = typer.Typer(help="研究任务查询与取消。", no_args_is_help=True)


def _alembic_config(database_url: str | None = None) -> AlembicConfig:
    root = Path(__file__).resolve().parents[3]
    ini_path = root / "alembic.ini"
    cfg = AlembicConfig(str(ini_path)) if ini_path.exists() else AlembicConfig()
    cfg.set_main_option("script_location", str(Path(__file__).resolve().parents[1] / "db" / "migrations"))
    url = database_url or get_settings().database_url
    cfg.set_main_option("sqlalchemy.url", to_sqlalchemy_dsn(url))
    return cfg


@db_app.command("migrate")
def cmd_db_migrate(
    revision: Annotated[str, typer.Argument(help="目标迁移版本（默认 head）。")] = "head",
) -> None:
    """执行 Alembic 向上迁移。"""
    alembic_cmd.upgrade(_alembic_config(), revision)
    print(f"Alembic 迁移完成：{revision}")


@db_app.command("downgrade")
def cmd_db_downgrade(
    revision: Annotated[str, typer.Argument(help="目标回滚版本（如 base）。")] = "base",
) -> None:
    """执行 Alembic 回滚迁移。"""
    alembic_cmd.downgrade(_alembic_config(), revision)
    print(f"Alembic 回滚完成：{revision}")


@db_app.command("current")
def cmd_db_current() -> None:
    """显示当前数据库迁移版本。"""
    alembic_cmd.current(_alembic_config(), verbose=True)


@db_app.command("setup-checkpointer")
def cmd_db_setup_checkpointer() -> None:
    """幂等初始化 `lg` schema 下的 LangGraph AsyncPostgresSaver 表。"""
    asyncio.run(setup_checkpointer(get_settings().database_url))
    print("LangGraph checkpointer (lg schema) 初始化完成。")


@user_app.command("create")
def cmd_user_create(
    ctx: typer.Context,
    username: Annotated[str, typer.Argument(help="登录用户名（不区分大小写）。")],
    role: Annotated[
        RoleName, typer.Option("--role", "-r", help="角色：researcher / approver / admin。")
    ] = "researcher",
    display_name: Annotated[str | None, typer.Option("--display-name", help="展示名称。")] = None,
    password: Annotated[str | None, typer.Option("--password", help="密码（未提供时交互式输入）。")] = None,
) -> None:
    """创建平台用户。"""
    pw = password or typer.prompt("请输入密码（不少于 8 位）", hide_input=True, confirmation_prompt=True)

    async def _run() -> dict[str, object]:
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                out = await AuthService(settings).create_user(
                    session,
                    username=username,
                    display_name=display_name or username,
                    password=pw,
                    role=role,
                    actor="cli:admin",
                )
                await session.commit()
                return out
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"已创建用户：{res['username']} ({res['id']}, role={res['role']})")


@apikey_app.command("create")
def cmd_apikey_create(
    ctx: typer.Context,
    user: Annotated[str, typer.Option("--user", "-u", help="所属用户名。")],
    name: Annotated[str, typer.Option("--name", "-n", help="密钥名称。")],
    role: Annotated[RoleName | None, typer.Option("--role", "-r", help="密钥角色（默认同所属用户）。")] = None,
    scope: Annotated[list[str] | None, typer.Option("--scope", help="附加权限范围（如 holdout:read）。")] = None,
    daily_cap: Annotated[int, typer.Option("--daily-cap", help="每日 trial 上限。")] = 60,
) -> None:
    """为指定用户签发 API Key（明文仅输出一次）。"""

    async def _run() -> dict[str, object]:
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                urow = (
                    await session.execute(
                        text("SELECT id, role::text AS role FROM ap.users WHERE username = :u AND is_active"),
                        {"u": user.strip()},
                    )
                ).first()
                if urow is None:
                    raise AlphaPilotError(f"未找到可用用户：{user}")
                urole: RoleName = str(urow.role)  # type: ignore[assignment]
                out = await AuthService(settings).create_api_key(
                    session,
                    user_id=str(urow.id),
                    user_role=urole,
                    name=name,
                    role=role,
                    scopes=scope or [],
                    daily_trial_cap=daily_cap,
                    actor="cli:admin",
                )
                await session.commit()
                return out
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"已创建 API Key：{res['name']} (id={res['id']}, role={res['role']})")
        print(f"Secret（仅此一次显示，请妥善保存）：{res['secret']}")


@audit_app.command("verify")
def cmd_audit_verify(ctx: typer.Context) -> None:
    """执行数据库内 + Python 离线双校验审计哈希链。"""
    settings = get_settings()
    engine = create_sync_engine(settings.database_url, pool_size=2)
    sf = make_sync_session_factory(engine)
    try:
        with sf() as session:
            res = verify_audit_chain_sync(session, python_cross_check=True)
    finally:
        engine.dispose()

    payload = {
        "ok": res.ok,
        "checked_rows": res.checked_rows,
        "head_seq": res.head_seq,
        "head_hash": res.head_hash,
        "problems": [{"chain_seq": p.chain_seq, "problem": p.problem} for p in res.problems],
    }
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif res.ok:
        print(f"审计哈希链校验通过：共 {res.checked_rows} 条，head_seq={res.head_seq}，head={res.head_hash}")
    else:
        print(f"审计哈希链校验失败！发现 {len(res.problems)} 处异常：{payload['problems']}")
    if not res.ok:
        raise typer.Exit(code=1)


@runs_app.command("list")
def cmd_runs_list(
    ctx: typer.Context,
    status: Annotated[str | None, typer.Option("--status", help="状态过滤。")] = None,
    limit: Annotated[int, typer.Option("--limit", help="返回条数。")] = 20,
) -> None:
    """列出研究任务。"""

    async def _run() -> dict[str, object]:
        engine = create_async_engine_ap(get_settings().database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                return await RunsService().list_runs(session, status=status, limit=limit)
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    items = res.get("items", [])
    if not isinstance(items, list) or not items:
        print("暂无研究任务。")
        return
    for r in items:
        if isinstance(r, dict):
            print(f"{r['id']} | {r['status']:17s} | {r.get('outcome') or '-':18s} | {r['goal'][:48]}")


@runs_app.command("show")
def cmd_runs_show(
    ctx: typer.Context,
    run_id: Annotated[str, typer.Argument(help="研究任务 ID。")],
) -> None:
    """查看单个研究任务详情。"""

    async def _run() -> dict[str, object]:
        engine = create_async_engine_ap(get_settings().database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                return await RunsService().get_run(session, run_id=run_id)
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"任务：{res['id']} | status={res['status']} | outcome={res['outcome']} | goal={res['goal']}")


@runs_app.command("tail")
def cmd_runs_tail(
    run_id: Annotated[str, typer.Argument(help="研究任务 ID。")],
    after_id: Annotated[int, typer.Option("--after", help="起始事件 ID。")] = 0,
    limit: Annotated[int, typer.Option("--limit", help="最多展示条数。")] = 50,
) -> None:
    """查看研究任务的最近事件轨迹。"""

    async def _run() -> list[dict[str, object]]:
        engine = create_async_engine_ap(get_settings().database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                return await RunsService().list_run_events_after(session, run_id=run_id, after_id=after_id, limit=limit)
        finally:
            await engine.dispose()

    events = asyncio.run(_run())
    for ev in events:
        print(f"#{ev['id']} [{ev['ts']}] {ev['type']} ({ev['node']}): {json.dumps(ev['payload'], ensure_ascii=False)}")


@runs_app.command("cancel")
def cmd_runs_cancel(
    ctx: typer.Context,
    run_id: Annotated[str, typer.Argument(help="研究任务 ID。")],
    reason: Annotated[str, typer.Option("--reason", help="取消原因。")] = "CLI 取消任务",
    user: Annotated[str | None, typer.Option("--user", "-u", help="操作用户名（默认读 AP_LOCAL_USER）。")] = None,
) -> None:
    """取消指定研究任务。"""
    uname = (user or os.environ.get("AP_LOCAL_USER") or "").strip()
    if not uname:
        raise AlphaPilotError("请通过 --user 或环境变量 AP_LOCAL_USER 指定操作用户")

    async def _run() -> dict[str, object]:
        engine = create_async_engine_ap(get_settings().database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                urow = (
                    await session.execute(
                        text(
                            "SELECT id, username::text AS username, display_name, role::text AS role "
                            "FROM ap.users WHERE username = :u"
                        ),
                        {"u": uname},
                    )
                ).first()
                if urow is None:
                    raise AlphaPilotError(f"未找到用户：{uname}")
                role_val: RoleName = str(urow.role)  # type: ignore[assignment]
                principal = Principal(
                    user_id=str(urow.id),
                    username=str(urow.username),
                    display_name=str(urow.display_name),
                    role=role_val,
                    auth_kind="jwt",
                )
                out = await RunsService().cancel_run(session, run_id=run_id, principal=principal, reason=reason)
                await session.commit()
                return out
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"已取消研究任务：{res['id']} -> status={res['status']}")
