"""生产闭环 CLI：`ap factor`、`ap trade paper`、`ap monitor report`（spec §5.7、ROADMAP M6）。"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import date
from pathlib import Path
from typing import Annotated, Any, Literal

import typer
from sqlalchemy import text

from alphapilot.core.errors import AlphaPilotError
from alphapilot.core.settings import get_settings
from alphapilot.data.lake import Lake
from alphapilot.data.panel import FactorPanel, load_course_panel
from alphapilot.data.snapshot import FileSnapshotRepository
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.db.engine import create_async_engine_ap, make_async_session_factory
from alphapilot.llm import (
    Accounting,
    FileCacheBackend,
    InMemoryAccountingStore,
    LLMCache,
    LLMRouter,
    load_llm_config,
)
from alphapilot.services.auth import Principal, RoleName
from alphapilot.services.catalog import FactorsService
from alphapilot.services.monitor import MonitorDailyService
from alphapilot.services.paper import PaperTradingService
from alphapilot.services.paper_ab_query import PaperAbQueryService
from alphapilot.worker.handlers import _build_default_providers

factor_app = typer.Typer(help="因子库查询与上线/下线审批发起。", no_args_is_help=True)
trade_app = typer.Typer(help="模拟盘每日运行、历史回放与对账。", no_args_is_help=True)
monitor_app = typer.Typer(help="收盘后监控诊断与每日报告生成。", no_args_is_help=True)


def _want_json(ctx: typer.Context, flag: bool) -> bool:
    return flag or bool((ctx.obj or {}).get("json", False))


async def _resolve_actor(username_opt: str | None) -> Principal:
    uname = (username_opt or os.environ.get("AP_LOCAL_USER") or "").strip()
    if not uname:
        raise AlphaPilotError("请通过 --user 或环境变量 AP_LOCAL_USER 指定本地操作用户")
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
            raise AlphaPilotError(f"未找到可用用户：{uname}")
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


# ---------- ap factor ----------


@factor_app.command("list")
def cmd_factor_list(
    ctx: typer.Context,
    status: Annotated[str | None, typer.Option("--status", help="按状态筛选。")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """列出因子库记录。"""

    async def _run() -> dict[str, object]:
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                return await FactorsService().list_factors(session, status=status)
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if _want_json(ctx, json_output):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        items = res.get("items", [])
        assert isinstance(items, list)  # noqa: S101
        for f in items:
            print(f"#{f['id']} {f['name']:<20} [{f['kind']}] status={f['status']} synthetic={f['is_synthetic']}")


@factor_app.command("show")
def cmd_factor_show(
    ctx: typer.Context,
    name_or_id: Annotated[str, typer.Argument(help="因子名或数字 ID。")],
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """查看单个因子详情与生命周期事件。"""

    async def _run() -> dict[str, object]:
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                if name_or_id.isdigit():
                    fid = int(name_or_id)
                else:
                    row = (
                        await session.execute(text("SELECT id FROM ap.factors WHERE name = :n"), {"n": name_or_id})
                    ).first()
                    if row is None:
                        raise AlphaPilotError(f"未找到因子：{name_or_id}")
                    fid = int(row.id)
                return await FactorsService().get_factor(session, factor_id=fid)
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if _want_json(ctx, json_output):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"因子 #{res['id']} {res['name']} ({res['status']}) expr={res.get('expr') or 'builtin'}")


@factor_app.command("promote")
def cmd_factor_promote(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="待发起上线审批的 approved 因子名。")],
    reason: Annotated[
        str, typer.Option("--reason", "-r", help="上线理由。")
    ] = "因子留出集与回测验证稳健，申请上线至生产策略版本",
    user: Annotated[str | None, typer.Option("--user", help="发起人用户名（默认读 AP_LOCAL_USER）。")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """为已批准因子发起上线（promote）审批单（审批通过后自动生成新 strategy_version）。"""

    async def _run() -> dict[str, object]:
        actor = await _resolve_actor(user)
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                row = (await session.execute(text("SELECT id FROM ap.factors WHERE name = :n"), {"n": name})).first()
                if row is None:
                    raise AlphaPilotError(f"未找到因子：{name}")
                out = await FactorsService().request_promote(
                    session,
                    factor_id=int(row.id),
                    principal=actor,
                    rationale=reason,
                )
                await session.commit()
                return out
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if _want_json(ctx, json_output):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"已创建上线审批单：{res['approval_id']}（请在审批中心或 ap review approve 审批）")


@factor_app.command("retire")
def cmd_factor_retire(
    ctx: typer.Context,
    name: Annotated[str, typer.Argument(help="待发起下线审批的因子名。")],
    reason: Annotated[
        str, typer.Option("--reason", "-r", help="下线理由。")
    ] = "因子近期监控出现显著衰减，申请下线退役",
    user: Annotated[str | None, typer.Option("--user", help="发起人用户名（默认读 AP_LOCAL_USER）。")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """为因子发起下线（retire）审批单。"""

    async def _run() -> dict[str, object]:
        actor = await _resolve_actor(user)
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                row = (await session.execute(text("SELECT id FROM ap.factors WHERE name = :n"), {"n": name})).first()
                if row is None:
                    raise AlphaPilotError(f"未找到因子：{name}")
                out = await FactorsService().request_retire(
                    session,
                    factor_id=int(row.id),
                    principal=actor,
                    rationale=reason,
                )
                await session.commit()
                return out
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if _want_json(ctx, json_output):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(f"已创建下线审批单：{res['approval_id']}")


# ---------- ap trade paper ----------


def _load_cli_panel(*, lake_dir: Path | None, snapshot_id: str | None, synthetic: bool) -> tuple[FactorPanel, str]:
    if synthetic:
        panel = synthetic_panel(n=40, seed=42)
        return panel, str(panel.snapshot_id or "snap_synthetic")
    settings = get_settings()
    lake = Lake(lake_dir or settings.lake_dir)
    repo = FileSnapshotRepository(lake.snapshots_dir)
    manifests = repo.list_manifests()
    if not manifests:
        raise AlphaPilotError("数据湖中尚无快照，请先执行 `ap data import-qtc` / `ap data update` 或传入 --synthetic")
    man = repo.load(snapshot_id) if snapshot_id else manifests[-1]
    return load_course_panel(lake, manifest=man), str(man.snapshot_id or snapshot_id or "snap_latest")


@trade_app.command("paper")
def cmd_trade_paper(
    ctx: typer.Context,
    trade_date: Annotated[
        str | None, typer.Option("--date", help="单日模拟盘交易日 YYYY-MM-DD（forward 模式）。")
    ] = None,
    replay_spec: Annotated[
        str | None, typer.Option("--replay", help="历史回放区间 START:END（YYYY-MM-DD:YYYY-MM-DD）。")
    ] = None,
    account: Annotated[str, typer.Option("--account", help="模拟盘账户 ID。")] = "paper-main",
    snapshot_id: Annotated[str | None, typer.Option("--snapshot", help="指定数据快照 ID。")] = None,
    allow_sealed_window: Annotated[
        bool, typer.Option("--allow-sealed-window", help="允许回放封存窗口（需 admin 角色，写 ledger 与审计）。")
    ] = False,
    synthetic: Annotated[bool, typer.Option("--synthetic", help="使用合成面板进行演示回放。")] = False,
    lake_dir: Annotated[Path | None, typer.Option("--lake", help="数据湖根目录。")] = None,
    user: Annotated[str | None, typer.Option("--user", help="操作用户（默认读 AP_LOCAL_USER）。")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """运行单日模拟盘或按区间历史回放并自动对账。"""
    if (trade_date is None) == (replay_spec is None):
        raise AlphaPilotError("必须且只能指定 --date D 或 --replay START:END 之一")

    panel, eff_snap = _load_cli_panel(lake_dir=lake_dir, snapshot_id=snapshot_id, synthetic=synthetic)

    async def _run() -> dict[str, object]:
        actor = await _resolve_actor(user)
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        svc = PaperTradingService()
        try:
            async with sf() as session:
                if replay_spec is not None:
                    parts = replay_spec.split(":")
                    if len(parts) != 2:
                        raise AlphaPilotError("--replay 格式须为 YYYY-MM-DD:YYYY-MM-DD")
                    s_dt, e_dt = date.fromisoformat(parts[0]), date.fromisoformat(parts[1])
                    rows = await svc.replay_range(
                        session,
                        account_id=account,
                        start_date=s_dt,
                        end_date=e_dt,
                        panel=panel,
                        snapshot_id=eff_snap,
                        actor=actor,
                        allow_sealed_window=allow_sealed_window,
                    )
                    await session.commit()
                    return {
                        "mode": "replay",
                        "account": account,
                        "days": len(rows),
                        "final_nav": rows[-1].nav if rows else 1.0,
                        "all_reconciled": all(r.reconciled for r in rows),
                        "kill_switch_engaged": any(r.kill_switch_engaged for r in rows),
                    }

                assert trade_date is not None  # noqa: S101
                td = date.fromisoformat(trade_date)
                summary = await svc.run_day(
                    session,
                    account_id=account,
                    trade_date=td,
                    mode="forward",
                    panel=panel,
                    snapshot_id=eff_snap,
                )
                await session.commit()
                return {
                    "mode": "forward",
                    "account": account,
                    "trade_date": summary.trade_date.isoformat(),
                    "status": summary.status,
                    "reused_idempotent": summary.reused_idempotent,
                    "nav": summary.nav,
                    "equity": summary.equity,
                    "reconciled": summary.reconciled,
                    "kill_switch_engaged": summary.kill_switch_engaged,
                }
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if _want_json(ctx, json_output):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res, ensure_ascii=False))


@trade_app.command("ab-create")
def cmd_trade_ab_create(
    ctx: typer.Context,
    name: Annotated[str, typer.Option("--name", help="A/B 对比实验名称。")],
    champion: Annotated[str, typer.Option("--champion", help="Champion 策略版本 ID（sv_...）。")],
    challenger: Annotated[str, typer.Option("--challenger", help="Challenger 策略版本 ID（sv_...）。")],
    mode: Annotated[str, typer.Option("--mode", help="模拟盘模式：forward 或 replay。")] = "forward",
    initial_cash: Annotated[float, typer.Option("--cash", help="初始资金。")] = 1_000_000.0,
    notes: Annotated[str, typer.Option("--notes", help="实验备注。")] = "",
    user: Annotated[str | None, typer.Option("--user", help="操作用户（默认读 AP_LOCAL_USER）。")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """创建多 strategy_version 并行模拟盘 A/B 实验（自动创建两个版本锁定账户）。"""
    eff_mode: Literal["forward", "replay"] = "replay" if mode == "replay" else "forward"

    async def _run() -> dict[str, Any]:
        actor = await _resolve_actor(user)
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                res = await PaperAbQueryService().create_experiment(
                    session,
                    name=name,
                    champion_sv_id=champion,
                    challenger_sv_id=challenger,
                    mode=eff_mode,
                    initial_cash=initial_cash,
                    notes=notes,
                    principal=actor,
                )
                await session.commit()
                return res
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if _want_json(ctx, json_output):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(
            f"已创建 A/B 实验 {res['id']}：Champion={res['champion_account_id']} ({res['champion_sv_id']}) "
            f"vs Challenger={res['challenger_account_id']} ({res['challenger_sv_id']})"
        )


@trade_app.command("ab-replay")
def cmd_trade_ab_replay(
    ctx: typer.Context,
    exp_id: Annotated[str, typer.Option("--exp", help="A/B 实验 ID（ab_...）。")],
    replay_spec: Annotated[str, typer.Option("--replay", help="回放区间 START:END（YYYY-MM-DD:YYYY-MM-DD）。")],
    snapshot_id: Annotated[str | None, typer.Option("--snapshot", help="指定数据快照 ID。")] = None,
    allow_sealed_window: Annotated[
        bool, typer.Option("--allow-sealed-window", help="允许回放封存窗口（需 admin 角色，双版本均写审计）。")
    ] = False,
    synthetic: Annotated[bool, typer.Option("--synthetic", help="使用合成面板进行演示回放。")] = False,
    lake_dir: Annotated[Path | None, typer.Option("--lake", help="数据湖根目录。")] = None,
    user: Annotated[str | None, typer.Option("--user", help="操作用户（默认读 AP_LOCAL_USER）。")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """在相同行情快照与交易日区间上并行回放 A/B 实验的两个策略版本。"""
    parts = replay_spec.split(":")
    if len(parts) != 2:
        raise AlphaPilotError("--replay 格式须为 YYYY-MM-DD:YYYY-MM-DD")
    s_dt, e_dt = date.fromisoformat(parts[0]), date.fromisoformat(parts[1])
    panel, eff_snap = _load_cli_panel(lake_dir=lake_dir, snapshot_id=snapshot_id, synthetic=synthetic)

    async def _run() -> dict[str, Any]:
        actor = await _resolve_actor(user)
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                res = await PaperTradingService().replay_ab_experiment(
                    session,
                    experiment_id=exp_id,
                    start_date=s_dt,
                    end_date=e_dt,
                    panel=panel,
                    snapshot_id=eff_snap,
                    actor=actor,
                    allow_sealed_window=allow_sealed_window,
                )
                await session.commit()
                return res
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if _want_json(ctx, json_output):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(res, ensure_ascii=False))


@trade_app.command("ab-compare")
def cmd_trade_ab_compare(
    ctx: typer.Context,
    account_a: Annotated[str, typer.Option("--a", help="Champion 模拟盘账户 ID。")],
    account_b: Annotated[str, typer.Option("--b", help="Challenger 模拟盘账户 ID。")],
    since: Annotated[str | None, typer.Option("--from", help="可选起始日期 YYYY-MM-DD。")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """对齐共同交易日对比两个模拟盘账户（净值、超额 IR、配对 t 检验与小样本功效警示）。"""
    since_dt = date.fromisoformat(since) if since else None

    async def _run() -> dict[str, Any]:
        settings = get_settings()
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                return await PaperAbQueryService().compare_accounts(
                    session,
                    account_a=account_a,
                    account_b=account_b,
                    since=since_dt,
                )
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if _want_json(ctx, json_output):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        sm = res.get("spread_metrics") or {}
        print(
            f"A/B 对比（{account_a} vs {account_b}）· 共同交易日 {res['n_common_days']} 天 · "
            f"累计超额={sm.get('cum_excess_return')} · IR={sm.get('information_ratio')} · "
            f"t={sm.get('paired_t_stat')} · p={sm.get('p_value')}"
        )


# ---------- ap monitor report ----------


@monitor_app.command("report")
def cmd_monitor_report(
    ctx: typer.Context,
    trade_date: Annotated[str, typer.Option("--date", help="监控日报日期 YYYY-MM-DD。")],
    account: Annotated[str, typer.Option("--account", help="模拟盘账户 ID。")] = "paper-main",
    no_llm: Annotated[bool, typer.Option("--no-llm", help="跳过 LLM，直接使用确定性兜底日报。")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """运行 Monitor Graph 生成当日监控日报与待审批运维建议。"""
    td = date.fromisoformat(trade_date)

    async def _run() -> dict[str, object]:
        settings = get_settings()
        router: LLMRouter | None = None
        cfg_path = settings.config_dir / "llm.yaml"
        if not no_llm and cfg_path.exists():
            llm_cfg = load_llm_config(cfg_path)
            provs = _build_default_providers(llm_cfg, {})
            if provs:
                router = LLMRouter(
                    llm_cfg,
                    providers=provs,
                    accounting=Accounting(budget=llm_cfg.budget, store=InMemoryAccountingStore()),
                    cache=LLMCache(mode=llm_cfg.cache.mode, backend=FileCacheBackend(Path(llm_cfg.cache.file_dir))),
                )
        engine = create_async_engine_ap(settings.database_url, pool_size=2)
        sf = make_async_session_factory(engine)
        try:
            async with sf() as session:
                res = await MonitorDailyService().run_daily_report(
                    session,
                    trade_date=td,
                    account_id=account,
                    router=router,
                )
                await session.commit()
                return res
        finally:
            await engine.dispose()

    res = asyncio.run(_run())
    if _want_json(ctx, json_output):
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(res["markdown"])
        print(
            f"\n[faithfulness_passed={res['faithfulness_passed']}, "
            f"alerts={len(res['alert_keys'])}, approvals={len(res['approval_ids'])}]"  # type: ignore[arg-type]
        )
