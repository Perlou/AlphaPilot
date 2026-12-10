"""参数网格与完整研究编排（严格仅限 IS 区间，越界抛 SealedWindowError，spec v1.2/v1.3）。"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

import numpy as np
import numpy.typing as npt
import pandas as pd

from alphapilot.core.errors import SealedWindowError
from alphapilot.quant.backtest.capacity import capacity_curve
from alphapilot.quant.backtest.metrics import deflated
from alphapilot.quant.config import StrategyConfig
from alphapilot.quant.research.context import ResearchContext, StrategyRun
from alphapilot.quant.research.splits import SampleSplit
from alphapilot.quant.research.trial_log import TrialSink


@dataclass
class Study:
    """IS 研究会话产出（严格不触碰 HOLDOUT / RESERVED）。"""

    base: StrategyConfig
    split: SampleSplit
    grid: pd.DataFrame
    is_excess: dict[str, pd.Series]
    runs: dict[str, StrategyRun]
    best: str
    run: StrategyRun
    dsr: dict[str, float | int]
    cost_table: pd.DataFrame
    capacity: pd.DataFrame

    @property
    def cfg(self) -> StrategyConfig:
        return self.run.cfg


def _assert_is_only(cfg: StrategyConfig, split: SampleSplit) -> None:
    cfg_is_end = date.fromisoformat(cfg.is_end)
    if cfg_is_end > split.is_end:
        raise SealedWindowError(
            f"研究网格/研究会话仅允许使用 IS 区间（<= {split.is_end.isoformat()}），"
            f"但配置 is_end={cfg_is_end.isoformat()} 已越界进入封存窗口"
        )


def default_grid(base: StrategyConfig) -> list[StrategyConfig]:
    """4 种模型 × 3 种持仓数 × 2 种换手上限 = 24 次试验。"""
    return [
        base.with_(
            model=model,
            n_top=n,
            max_turnover=to,
            max_weight=max(base.max_weight, 1.0 / n),
        )
        for model in ("equal", "icw", "ridge", "hgb")
        for n in (10, 20, 30)
        for to in (0.3, 1.0)
    ]


def run_grid(
    ctx: ResearchContext,
    grid: Sequence[StrategyConfig],
    *,
    split: SampleSplit,
    log: TrialSink | None = None,
) -> tuple[pd.DataFrame, dict[str, pd.Series], dict[str, StrategyRun]]:
    """在 IS 区间内运行参数网格，禁止越过 split.is_end。"""
    rows: list[dict[str, object]] = []
    is_excess: dict[str, pd.Series] = {}
    runs: dict[str, StrategyRun] = {}

    for cfg in grid:
        _assert_is_only(cfg, split)
        run = ctx.run(cfg, start=cfg.is_start, end=cfg.is_end)
        s = run.summary("is")
        metrics = {
            "is_information_ratio": s.get("information_ratio", float("nan")),
            "is_excess_cagr": s.get("excess_cagr", float("nan")),
            "is_cagr": s.get("cagr", float("nan")),
            "is_sharpe": s.get("sharpe", float("nan")),
            "monthly_turnover": s.get("monthly_turnover", float("nan")),
        }
        if log is not None:
            log.log({"label": cfg.short(), "config": cfg.to_dict(), "window": "IS", "metrics": metrics})
        rows.append(
            {
                "label": cfg.short(),
                "model": cfg.model,
                "n_top": cfg.n_top,
                "max_turnover": cfg.max_turnover,
                **metrics,
            }
        )
        is_excess[cfg.short()] = run.excess(period="is")
        runs[cfg.short()] = run

    return pd.DataFrame(rows).set_index("label"), is_excess, runs


def select_best(table: pd.DataFrame, metric: str = "is_information_ratio") -> str:
    """按样本内指标选择最优配置标签。"""
    return str(table[metric].idxmax())


def yearly_table(run: StrategyRun, bench: str = "ew_universe") -> pd.DataFrame:
    """按自然年汇总策略扣费收益、基准收益与超额收益。"""
    net = run.net()
    b = run.bench_ret(bench)
    df = pd.DataFrame({"strategy_net": net, "bench": b})
    years = pd.DatetimeIndex(df.index).year
    g = (1.0 + df).groupby(years).prod() - 1.0
    g["excess"] = g["strategy_net"] - g["bench"]
    g.index.name = "year"
    return g


def run_study(
    ctx: ResearchContext,
    base: StrategyConfig,
    *,
    split: SampleSplit,
    log: TrialSink | None = None,
    cost_multipliers: Sequence[float] = (0.0, 1.0, 2.0, 3.0),
    aums: npt.ArrayLike | None = None,
) -> Study:
    """完整 IS 研究流水线：参数网格 → IS 选优 → IS DSR → IS 成本敏感性 → IS 容量估计。"""
    _assert_is_only(base, split)
    grid = default_grid(base)
    table, is_excess, runs = run_grid(ctx, grid, split=split, log=log)
    best = select_best(table)
    best_run = runs[best]
    dsr = deflated(is_excess[best], list(is_excess.values()))

    cost_rows: list[dict[str, object]] = []
    for mult in cost_multipliers:
        r = ctx.run(best_run.cfg.with_(cost_multiplier=mult), start=best_run.cfg.is_start, end=best_run.cfg.is_end)
        s = r.summary("is")
        cost_rows.append(
            {
                "cost_multiplier": mult,
                "window": "IS",
                "cagr": s.get("cagr", float("nan")),
                "excess_cagr": s.get("excess_cagr", float("nan")),
                "information_ratio": s.get("information_ratio", float("nan")),
            }
        )
    cost_table = pd.DataFrame(cost_rows)

    aum_arr = np.asarray(aums, dtype=float) if aums is not None else np.logspace(6, 10, 17)
    lo, hi = pd.Timestamp(best_run.cfg.is_start), pd.Timestamp(best_run.cfg.is_end)
    is_trades = {d: w for d, w in best_run.bt.trades.items() if lo <= d <= hi}
    cap = capacity_curve(is_trades, ctx.adv, ctx.vol, aum_arr, years=max(len(is_trades) / 12.0, 1e-6))

    return Study(
        base=base,
        split=split,
        grid=table,
        is_excess=is_excess,
        runs=runs,
        best=best,
        run=best_run,
        dsr=dsr,
        cost_table=cost_table,
        capacity=cap,
    )
