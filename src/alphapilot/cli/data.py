"""数据层 CLI：`ap data import-qtc`、`ap data status`、`ap data snapshot`。"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path
from typing import Annotated

import typer

from alphapilot.core.settings import get_settings
from alphapilot.data.importers import import_qtc
from alphapilot.data.lake import Lake
from alphapilot.data.refresh import refresh_lake
from alphapilot.data.snapshot import FileSnapshotRepository, create_snapshot, verify_snapshot

data_app = typer.Typer(help="数据湖导入、状态检查与不可变快照管理。", no_args_is_help=True)


def _want_json(ctx: typer.Context, flag: bool) -> bool:
    return flag or bool((ctx.obj or {}).get("json", False))


def _resolve_lake(lake_dir: Path | None) -> Lake:
    root = lake_dir if lake_dir is not None else get_settings().lake_dir
    return Lake(root)


@data_app.command("import-qtc")
def cmd_import_qtc(
    ctx: typer.Context,
    *,
    src: Annotated[Path, typer.Option("--src", help="qtc 缓存目录路径（如 ../qtc/data/cache）。")],
    lake_dir: Annotated[Path | None, typer.Option("--lake", help="AlphaPilot 数据湖根目录。")] = None,
    snapshot: Annotated[bool, typer.Option("--snapshot/--no-snapshot", help="导入后创建不可变快照。")] = True,
    universe_id: Annotated[str, typer.Option("--universe", help="快照绑定的股票池 ID。")] = "course_panel_v1",
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """从 qtc 缓存目录导入课程面板与历史行情到 AlphaPilot CAS 数据湖。"""
    lake = _resolve_lake(lake_dir)
    report = import_qtc(src, lake)
    payload: dict[str, object] = {"lake": str(lake.root), "import": report.to_dict()}
    if snapshot and lake.symbols("daily/"):
        snap_id, manifest = create_snapshot(lake, universe_id=universe_id)
        payload["snapshot"] = {
            "snapshot_id": snap_id,
            "content_hash": manifest.content_hash,
            "n_symbols": manifest.n_symbols,
            "date_min": manifest.date_min.isoformat(),
            "date_max": manifest.date_max.isoformat(),
        }
    if _want_json(ctx, json_output):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"导入完成：symbols={report.symbols}, files_read={report.files_read}, "
            f"objects_written={report.objects_written}, skipped={len(report.skipped)}"
        )
        if "snapshot" in payload:
            snap_info = payload["snapshot"]
            assert isinstance(snap_info, dict)  # noqa: S101
            print(f"已创建快照：{snap_info['snapshot_id']} ({snap_info['date_min']} ~ {snap_info['date_max']})")


@data_app.command("status")
def cmd_status(
    ctx: typer.Context,
    lake_dir: Annotated[Path | None, typer.Option("--lake", help="AlphaPilot 数据湖根目录。")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """查看数据湖对象、标的数量、日期范围与最新快照状态。"""
    lake = _resolve_lake(lake_dir)
    info = lake.stats()
    repo = FileSnapshotRepository(lake.snapshots_dir)
    manifests = repo.list_manifests()
    info["latest_snapshot"] = (
        {
            "snapshot_id": manifests[-1].snapshot_id,
            "universe_id": manifests[-1].universe_id,
            "as_of": manifests[-1].as_of.isoformat(),
            "is_synthetic": manifests[-1].is_synthetic,
            "content_hash": manifests[-1].content_hash,
        }
        if manifests
        else None
    )
    if _want_json(ctx, json_output):
        print(json.dumps(info, ensure_ascii=False, indent=2))
    else:
        print(
            f"数据湖 {info['root']}：标的 {info['daily_symbols']} 只，"
            f"区间 {info['date_min']} ~ {info['date_max']}，"
            f"CAS 对象 {info['objects']} 个，快照 {info['snapshots']} 个"
        )


@data_app.command("snapshot")
def cmd_snapshot(
    ctx: typer.Context,
    *,
    universe_id: Annotated[str, typer.Option("--universe", help="股票池 ID。")] = "course_panel_v1",
    as_of: Annotated[str | None, typer.Option("--as-of", help="快照截止日期 YYYY-MM-DD。")] = None,
    lake_dir: Annotated[Path | None, typer.Option("--lake", help="AlphaPilot 数据湖根目录。")] = None,
    verify: Annotated[bool, typer.Option("--verify/--no-verify", help="创建后校验全部 CAS 对象哈希。")] = True,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """为当前数据湖 HEAD 创建不可变快照（幂等，相同内容复用既有 snap_<ULID>）。"""
    lake = _resolve_lake(lake_dir)
    as_of_date = date.fromisoformat(as_of) if as_of else None
    snap_id, manifest = create_snapshot(lake, universe_id=universe_id, as_of=as_of_date)
    verify_errors = verify_snapshot(lake, manifest) if verify else []
    payload = {
        "snapshot_id": snap_id,
        "universe_id": manifest.universe_id,
        "as_of": manifest.as_of.isoformat(),
        "date_min": manifest.date_min.isoformat(),
        "date_max": manifest.date_max.isoformat(),
        "n_symbols": manifest.n_symbols,
        "entries_count": len(manifest.entries),
        "is_synthetic": manifest.is_synthetic,
        "content_hash": manifest.content_hash,
        "known_biases_count": len(manifest.known_biases),
        "verified": len(verify_errors) == 0,
        "verify_errors": verify_errors,
    }
    if _want_json(ctx, json_output):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"快照 {snap_id}（{manifest.universe_id}，{manifest.date_min} ~ {manifest.date_max}，"
            f"hash={manifest.content_hash[:12]}，verified={payload['verified']}）"
        )


@data_app.command("update")
def cmd_update(
    ctx: typer.Context,
    *,
    universe_id: Annotated[
        str, typer.Option("--universe", help="股票池 ID（hs300_current 或 course_panel_v1）。")
    ] = "hs300_current",
    end: Annotated[str | None, typer.Option("--end", help="刷新截止日期 YYYY-MM-DD（默认今日）。")] = None,
    lake_dir: Annotated[Path | None, typer.Option("--lake", help="AlphaPilot 数据湖根目录。")] = None,
    snapshot: Annotated[bool, typer.Option("--snapshot/--no-snapshot", help="刷新后生成不可变快照。")] = True,
    max_symbols: Annotated[int | None, typer.Option("--max-symbols", help="仅刷新前 N 只标的（调试用）。")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """将指定股票池（含沪深 300 成分股）刷新至最新交易日并生成带偏差披露的不可变快照。"""
    lake = _resolve_lake(lake_dir)
    end_dt = date.fromisoformat(end) if end else None
    rep = refresh_lake(
        lake,
        universe_id=universe_id,
        end_date=end_dt,
        create_snap=snapshot,
        max_symbols=max_symbols,
    )
    payload = rep.to_dict()
    if _want_json(ctx, json_output):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"刷新完成：{rep.universe_id}（as_of={rep.as_of}），"
            f"成功 {rep.symbols_updated}/{rep.symbols_requested}，失败 {len(rep.symbols_failed)}，"
            f"快照={rep.snapshot_id or '未生成'}，偏差披露={len(rep.known_biases)} 条"
        )
