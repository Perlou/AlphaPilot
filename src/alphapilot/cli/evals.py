"""评测套件 CLI：`ap eval run --suite core|smoke|null-stats`（testing-and-evals.md §8.1）。"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal

import typer
import yaml

from alphapilot.core.clock import CN_TZ
from alphapilot.evals.metrics import render_eval_markdown
from alphapilot.evals.runner import run_eval_suite

eval_app = typer.Typer(
    help="运行 AlphaPilot 评测套件（植入召回、零信号 FDR、护栏对抗、多模型对比）。", no_args_is_help=True
)


def _want_json(ctx: typer.Context, flag: bool) -> bool:
    return flag or bool((ctx.obj or {}).get("json", False))


@eval_app.command("run")
def cmd_eval_run(
    ctx: typer.Context,
    suite: Annotated[str, typer.Option("--suite", help="评测套件：core | smoke | null-stats。")] = "core",
    matrix: Annotated[Path | None, typer.Option("--matrix", help="多模型对比矩阵 YAML 路径。")] = None,
    seed: Annotated[int, typer.Option("--seed", help="评测随机种子。")] = 20261108,
    out: Annotated[Path | None, typer.Option("--out", help="输出目录（默认 outputs/evals/<ts>_<suite>/）。")] = None,
    thresholds: Annotated[Path | None, typer.Option("--thresholds", help="自定义门槛 YAML 文件。")] = None,
    assert_thresholds: Annotated[
        bool, typer.Option("--assert-thresholds/--no-assert-thresholds", help="未达门槛时以退出码 1 失败。")
    ] = True,
    json_output: Annotated[bool, typer.Option("--json", help="输出 JSON。")] = False,
) -> None:
    """运行评测套件，输出 summary.json / cases.jsonl / report.md / manifest.json 并核验门槛。"""
    if suite not in ("core", "smoke", "null-stats"):
        raise typer.BadParameter(f"不支持的 suite：{suite}（可选 core / smoke / null-stats）")
    suite_lit: Literal["core", "smoke", "null-stats"] = suite  # type: ignore[assignment]

    variants: list[str] | None = None
    if matrix is not None and matrix.exists():
        raw_m = yaml.safe_load(matrix.read_text(encoding="utf-8")) or {}
        if isinstance(raw_m, dict) and isinstance(raw_m.get("variants"), dict):
            variants = [str(k) for k in raw_m["variants"]]

    ts_tag = datetime.now(CN_TZ).strftime("%Y%m%d_%H%M%S")
    out_dir = out or (Path("outputs/evals") / f"{ts_tag}_{suite_lit}")

    summary = asyncio.run(
        run_eval_suite(
            suite=suite_lit,
            variants=variants,
            seed=seed,
            out_dir=out_dir,
            thresholds_path=thresholds,
        )
    )

    if _want_json(ctx, json_output):
        print(json.dumps(summary.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(render_eval_markdown(summary))
        print(f"评测产物已写入：{out_dir}")

    if assert_thresholds and not summary.passed:
        raise typer.Exit(code=1)
