"""回测 CLI：`ap backtest run`（强制执行封存窗口护栏 SealedWindowError，spec v1.3 §5.7）。"""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path
from typing import Annotated, Any

import numpy as np
import typer

from alphapilot.core.errors import ConfigError, SealedWindowError
from alphapilot.core.manifest import run_manifest
from alphapilot.core.settings import get_settings
from alphapilot.data.lake import Lake
from alphapilot.data.panel import FactorPanel, PanelDataSource, load_course_panel
from alphapilot.data.sources.fallback import SyntheticPolicy, policy_from_env
from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.quant.config import load_config
from alphapilot.quant.research.context import ResearchContext
from alphapilot.quant.research.splits import qtc09_split
from alphapilot.quant.research.trial_log import JsonlTrialLog

backtest_app = typer.Typer(help="策略回测与评估（遵守样本切分与封存窗口护栏）。", no_args_is_help=True)


def _want_json(ctx: typer.Context, flag: bool) -> bool:
    return flag or bool((ctx.obj or {}).get("json", False))


def _clean_json(val: Any) -> Any:
    if isinstance(val, dict):
        return {str(k): _clean_json(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_clean_json(v) for v in val]
    if isinstance(val, float) and not np.isfinite(val):
        return None
    if hasattr(val, "isoformat"):
        return str(val.isoformat())
    return val


def _load_panel(lake_dir: Path | None, *, force_synthetic: bool) -> FactorPanel:
    policy = SyntheticPolicy.FORCE if force_synthetic else policy_from_env(SyntheticPolicy.AUTO)
    if policy is SyntheticPolicy.FORCE:
        return synthetic_panel()
    root = lake_dir if lake_dir is not None else get_settings().lake_dir
    lake = Lake(root, read_only=True)
    if lake.symbols("daily/"):
        return load_course_panel(lake)
    if policy is SyntheticPolicy.NEVER:
        raise ConfigError(f"数据湖 {root} 为空且 AP_SYNTHETIC_FALLBACK=never；请先执行 `ap data import-qtc`")
    return synthetic_panel()


@backtest_app.command("run")
def cmd_backtest_run(
    ctx: typer.Context,
    *,
    config: Annotated[Path, typer.Option("-c", "--config", help="策略配置文件路径（YAML）。")] = Path(
        "configs/strategy.yaml"
    ),
    factors: Annotated[str, typer.Option("--factors", help="因子集来源：builtin 或 production。")] = "builtin",
    from_date: Annotated[
        str | None,
        typer.Option("--from", help="回测起始日 YYYY-MM-DD（默认 strategy.yaml is_start）。"),
    ] = None,
    to_date: Annotated[
        str | None,
        typer.Option("--to", help="回测结束日 YYYY-MM-DD（默认 strategy.yaml is_end）。"),
    ] = None,
    lake_dir: Annotated[Path | None, typer.Option("--lake", help="AlphaPilot 数据湖根目录。")] = None,
    out_dir: Annotated[
        Path | None,
        typer.Option("--out", help="输出目录（保存 summary.json 与 trials.jsonl）。"),
    ] = None,
    allow_sealed_window: Annotated[
        bool,
        typer.Option("--allow-sealed-window", help="允许触及封存窗口（HOLDOUT/RESERVED），仅限 admin 审计使用。"),
    ] = False,
    synthetic: Annotated[bool, typer.Option("--synthetic", help="强制使用合成面板运行回测。")] = False,
    json_output: Annotated[bool, typer.Option("--json", help="输出机器可读 JSON。")] = False,
) -> None:
    """按策略配置运行回测；未加 --allow-sealed-window 时禁止触及 HOLDOUT / RESERVED 封存窗口（退出码 5）。"""
    if factors not in ("builtin", "production"):
        raise ConfigError(f"--factors 仅支持 builtin 或 production，收到：{factors!r}")

    cfg = load_config(config)
    req_start = date.fromisoformat(from_date) if from_date else date.fromisoformat(cfg.is_start)
    req_end = date.fromisoformat(to_date) if to_date else date.fromisoformat(cfg.is_end)
    if req_start > req_end:
        raise ConfigError(f"回测起止区间非法：{req_start} > {req_end}")

    panel = _load_panel(lake_dir, force_synthetic=synthetic)
    split = qtc09_split(data_end=panel.dates[-1].date())
    window = split.classify_range(req_start, req_end)
    touches_sealed = split.touches_sealed(req_start, req_end)
    touches_holdout = split.touches_holdout(req_start, req_end)

    if touches_sealed and not allow_sealed_window:
        raise SealedWindowError(
            f"请求区间 {req_start.isoformat()}..{req_end.isoformat()} 触及封存窗口 {window.value} "
            f"（split={split.split_id}，IS 截止 {split.is_end.isoformat()}）。"
            "如需审计封存窗口，请以 admin 身份显式传入 --allow-sealed-window。"
        )

    source = PanelDataSource(panel)
    r_ctx = ResearchContext(source)
    run = r_ctx.run(cfg, start=req_start, end=req_end)
    summary = run.summary(period="all")
    cfg_dict = cfg.to_dict()
    config_hash = hashlib.sha256(json.dumps(cfg_dict, sort_keys=True).encode("utf-8")).hexdigest()[:12]
    manifest = run_manifest(cfg_dict, extra={"data_label": source.label()})

    result_payload: dict[str, Any] = _clean_json(
        {
            "config_name": cfg.name,
            "factors_mode": factors,
            "split_id": split.split_id,
            "window": window.value,
            "holdout_window_id": split.holdout_window_id if touches_holdout else None,
            "range_start": req_start.isoformat(),
            "range_end": req_end.isoformat(),
            "is_synthetic": panel.is_synthetic,
            "summary": summary,
            "manifest": manifest,
        }
    )

    if out_dir is not None:
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "summary.json").write_text(
            json.dumps(result_payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tlog = JsonlTrialLog(out_dir / "trials.jsonl", fresh=False)
        tlog.log(
            {
                "tool": "cli_backtest",
                "split_id": split.split_id,
                "window": window.value,
                "holdout_window_id": split.holdout_window_id if touches_holdout else None,
                "range_start": req_start.isoformat(),
                "range_end": req_end.isoformat(),
                "factors_mode": factors,
                "config_hash": config_hash,
                "metrics": result_payload["summary"],
            }
        )

    if _want_json(ctx, json_output):
        print(json.dumps(result_payload, ensure_ascii=False, indent=2))
    else:
        tag = "合成数据" if panel.is_synthetic else "真实数据"
        cagr = summary.get("cagr", float("nan"))
        sharpe = summary.get("sharpe", float("nan"))
        mdd = summary.get("max_drawdown", float("nan"))
        ir = summary.get("information_ratio", float("nan"))
        print(
            f"回测完成 [{cfg.name}] ({tag} | {window.value} | {req_start}..{req_end})："
            f"CAGR={cagr:.2%}, Sharpe={sharpe:.2f}, MDD={mdd:.2%}, IR={ir:.2f}"
        )
