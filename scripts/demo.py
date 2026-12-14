"""AlphaPilot 一键离线演示脚本（M7 交付物：演示数据 + Alpha158 基线 + 模拟盘对账 + Evals 冒烟）。

用法：
    AP_OFFLINE=1 uv run python scripts/demo.py [--out outputs/demo]
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from alphapilot.evals.datasets import planted_panel
from alphapilot.evals.runner import run_eval_suite
from alphapilot.pipeline.strategy_version import BuiltinFactorRow, StrategyVersionSpec, run_daily
from alphapilot.quant.config import StrategyConfig
from alphapilot.quant.dsl.compile import DslFactorRow
from alphapilot.quant.factors.alpha158 import ALPHA158_DEFS, register_alpha158
from alphapilot.quant.factors.registry import FactorContext, default_registry
from alphapilot.trading.gateways.paper import PaperState


def _write_demo_summary(out_dir: Path, result: dict[str, object]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "demo_summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")


def run_demo(out_dir: Path) -> dict[str, object]:
    """执行端到端离线演示并输出摘要与产物。"""
    # 1. 生成确定性植入演示面板（is_synthetic=True，明确标注仅供演示）
    ds = planted_panel(n_stocks=40, seed=2026, plants=("lowvol", "lowturn"), strength="strong")
    panel = ds.panel

    # 2. 注册 Alpha158 24 因子基线库并评估截面覆盖率
    reg = default_registry()
    a158_names = register_alpha158(reg)
    ctx = FactorContext(panel, panel.dates[-5:])
    sample_val = reg.compute("a158_std_20", ctx)
    a158_cov = float(sample_val.notna().mean().mean())

    # 3. 使用编译后的 DSL 因子执行单日模拟盘回放与对账
    lowvol_def = next(d for d in ALPHA158_DEFS if d.name == "a158_std_20")
    lowvol_spec = reg.get("a158_std_20")
    sv = StrategyVersionSpec(
        id="sv_demo_v1",
        seq=1,
        factor_set=(
            BuiltinFactorRow(name="ep"),
            BuiltinFactorRow(name="bp"),
            DslFactorRow(
                name=lowvol_def.name,
                expr=lowvol_def.expr,
                canonical_hash=str(lowvol_spec.canonical_hash or ""),
                family=lowvol_def.family,
                description=lowvol_def.description,
            ),
        ),
        config=StrategyConfig(
            name="demo_multifactor",
            factors=("ep", "bp", "a158_std_20"),
            model="equal",
            n_top=10,
            max_weight=0.15,
        ),
        config_hash="demo_hash",
        effective_from=panel.dates[-10].date(),
    )
    td = panel.dates[-5].date()
    outcome = run_daily(
        sv,
        mode="replay",
        trade_date=td,
        panel=panel,
        state=PaperState(account_id="paper-demo", trade_date=td, cash=1_000_000.0),
    )

    # 4. 运行 eval-smoke 套件并输出报告
    eval_summary = asyncio.run(run_eval_suite(suite="smoke", seed=20261108, out_dir=out_dir / "eval_smoke"))

    result: dict[str, object] = {
        "demo_snapshot_id": panel.snapshot_id,
        "is_synthetic": panel.is_synthetic,
        "alpha158_count": len(a158_names),
        "alpha158_sample_coverage": round(a158_cov, 4),
        "paper_replay_status": outcome.status,
        "paper_reconciled": bool(outcome.execution_report.reconciled) if outcome.execution_report else True,
        "paper_cash_after": round(outcome.next_state.cash, 2),
        "eval_smoke_passed": eval_summary.passed,
        "out_dir": str(out_dir),
    }
    _write_demo_summary(out_dir, result)
    return result


def main() -> None:
    parser = argparse.ArgumentParser(description="AlphaPilot 一键离线演示脚本")
    parser.add_argument("--out", type=Path, default=Path("outputs/demo"))
    args = parser.parse_args()
    res = run_demo(args.out)
    print(json.dumps(res, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
