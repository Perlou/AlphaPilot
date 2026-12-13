"""审批终端命令：`ap review list | show | approve | reject`（api.md §6、ROADMAP M4）。"""

from __future__ import annotations

import asyncio
import json
import os
from typing import Annotated, Literal

import typer
from sqlalchemy import text

from alphapilot.core.errors import AlphaPilotError
from alphapilot.core.settings import get_settings
from alphapilot.db.engine import create_async_engine_ap, make_async_session_factory
from alphapilot.services.approvals_pg import PgApprovalService
from alphapilot.services.auth import Principal, RoleName

review_app = typer.Typer(help="人工审批队列管理（查看与审批决策）。", no_args_is_help=True)


async def _resolve_local_principal(username_opt: str | None) -> Principal:
    uname = (username_opt or os.environ.get("AP_LOCAL_USER") or "").strip()
    if not uname:
        raise AlphaPilotError("Postgres 模式下 CLI 审批必须指定 --user 或环境变量 AP_LOCAL_USER")
    settings = get_settings()
    engine = create_async_engine_ap(settings.database_url, pool_size=2)
    sf = make_async_session_factory(engine)
    try:
        async with sf() as session:
            row = (
                await session.execute(
                    text(
                        """
                        SELECT id, username::text AS username, display_name, role::text AS role, is_active
                          FROM ap.users WHERE username = :u
                        """
                    ),
                    {"u": uname},
                )
            ).first()
        if row is None or not bool(row.is_active):
            raise AlphaPilotError(f"未找到可用审批用户：{uname}")
        role_val: RoleName = str(row.role)  # type: ignore[assignment]
        return Principal(
            user_id=str(row.id),
            username=str(row.username),
            display_name=str(row.display_name),
            role=role_val,
            auth_kind="jwt",
        )
    finally:
        await engine.dispose()


@review_app.command("list")
def cmd_review_list(
    ctx: typer.Context,
    status: Annotated[
        str | None, typer.Option("--status", help="状态过滤（pending/approved/rejected/expired）。")
    ] = "pending",
    kind: Annotated[
        str | None, typer.Option("--kind", help="类型过滤（holdout/register/promote/retire/ops_action）。")
    ] = None,
    limit: Annotated[int, typer.Option("--limit", help="返回条数。")] = 20,
) -> None:
    """列出审批队列。"""

    async def _run() -> dict[str, object]:
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                return await PgApprovalService().list_approvals(
                    session,
                    status=None if status == "all" else status,
                    kind=kind,
                    limit=limit,
                )
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    items = res.get("items", [])
    if not isinstance(items, list) or not items:
        print("当前无匹配审批单。")
        return
    for it in items:
        if isinstance(it, dict):
            subj = it.get("subject", {})
            print(
                f"{it['id']} | {it['kind']:10s} | {it['status']:8s} | v{it['version']} "
                f"| {subj.get('type')}:{subj.get('id')} | exp={it['expires_at']}"
            )


@review_app.command("show")
def cmd_review_show(
    ctx: typer.Context,
    approval_id: Annotated[str, typer.Argument(help="审批单 ID（apv_...）。")],
) -> None:
    """查看审批单详情与候选明细。"""

    async def _run() -> dict[str, object]:
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                return await PgApprovalService().get_approval(session, approval_id=approval_id)
        finally:
            await engine.dispose()

    apv = asyncio.run(_run())
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(apv, ensure_ascii=False, indent=2))
        return
    print(f"审批单：{apv['id']} | kind={apv['kind']} | status={apv['status']} | version={apv['version']}")
    items = apv.get("items", [])
    if isinstance(items, list):
        for it in items:
            if isinstance(it, dict):
                tag = "HARD_FAIL" if it.get("hard_fail") else "OK"
                print(f"  [{it['item_no']}] key={it['candidate_key']} | {tag} | selected={it.get('selected')}")


def _decide_cli(
    ctx: typer.Context,
    *,
    approval_id: str,
    decision: Literal["approve", "reject"],
    reason: str,
    select: str,
    name_pairs: list[str],
    user: str | None,
) -> None:
    sel_keys = [k.strip() for k in select.split(",") if k.strip()] if select else []
    names: dict[str, str] = {}
    for pair in name_pairs:
        if "=" in pair:
            k, v = pair.split("=", 1)
            names[k.strip()] = v.strip()

    async def _run() -> dict[str, object]:
        principal = await _resolve_local_principal(user)
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                svc = PgApprovalService()
                cur = await svc.get_approval(session, approval_id=approval_id)
                out = await svc.decide(
                    session,
                    approval_id=approval_id,
                    actor=principal,
                    decision=decision,
                    reason=reason,
                    selected_candidate_keys=sel_keys,
                    names=names,
                    if_match_version=int(cur["version"]),
                    require_if_match=True,
                    channel="cli_local",
                )
                await session.commit()
                return out
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"已提交审批：{res['id']} -> {res['status']} (v{res['version']})")


@review_app.command("approve")
def cmd_review_approve(
    ctx: typer.Context,
    approval_id: Annotated[str, typer.Argument(help="审批单 ID。")],
    reason: Annotated[str, typer.Option("--reason", "-r", help="审批理由（不少于 10 个字符）。")],
    select: Annotated[str, typer.Option("--select", "-s", help="选中的候选 key（逗号分隔）。")] = "",
    name: Annotated[list[str] | None, typer.Option("--name", help="register 命名覆写，格式 key=factor_name。")] = None,
    user: Annotated[str | None, typer.Option("--user", "-u", help="操作用户名（默认读 AP_LOCAL_USER）。")] = None,
) -> None:
    """批准审批单。"""
    _decide_cli(
        ctx,
        approval_id=approval_id,
        decision="approve",
        reason=reason,
        select=select,
        name_pairs=name or [],
        user=user,
    )


@review_app.command("reject")
def cmd_review_reject(
    ctx: typer.Context,
    approval_id: Annotated[str, typer.Argument(help="审批单 ID。")],
    reason: Annotated[str, typer.Option("--reason", "-r", help="拒绝理由（不少于 10 个字符）。")],
    user: Annotated[str | None, typer.Option("--user", "-u", help="操作用户名（默认读 AP_LOCAL_USER）。")] = None,
) -> None:
    """拒绝审批单。"""
    _decide_cli(
        ctx,
        approval_id=approval_id,
        decision="reject",
        reason=reason,
        select="",
        name_pairs=[],
        user=user,
    )
