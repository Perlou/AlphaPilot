"""监控指标与确定性告警（迁移自 mini_quant/monitor/health.py，英文键名，无 LLM）。"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

import numpy as np
import pandas as pd

THRESHOLDS: Final[dict[str, float | int]] = {
    "ic_recent_window": 6,
    "psi_watch": 0.10,
    "psi_drift": 0.25,
    "fill_rate_min": 0.95,
    "arrival_bp_max": 30.0,
    "drawdown_warn": -0.15,
    "tracking_error_max": 0.15,
}


@dataclass(frozen=True)
class Alert:
    """确定性监控告警（key 作为 alerts.fingerprint 前缀）。"""

    level: str  # P1 / P2
    key: str
    message: str


def nav_metrics(nav: pd.Series, bench: pd.Series, periods: int = 252) -> dict[str, float]:
    """同频净值与基准的核心监控指标。"""
    ret = nav.pct_change(fill_method=None).dropna()
    bret = bench.pct_change(fill_method=None).dropna()
    excess = (ret - bret.reindex(ret.index)).dropna()
    dd = nav / nav.cummax() - 1.0
    sd = float(ret.std())
    return {
        "cum_return": float(nav.iloc[-1] / nav.iloc[0] - 1.0),
        "bench_cum_return": float(bench.iloc[-1] / bench.iloc[0] - 1.0),
        "cum_excess": float(np.prod(1.0 + excess.to_numpy(dtype=float)) - 1.0),
        "ann_vol": float(sd * np.sqrt(periods)),
        "sharpe": float(ret.mean() / sd * np.sqrt(periods)) if sd > 0.0 else float("nan"),
        "current_drawdown": float(dd.iloc[-1]),
        "max_drawdown": float(dd.min()),
        "te_20": float(excess.tail(20).std() * np.sqrt(periods)),
    }


def factor_health(ic: pd.DataFrame, recent: int | None = None) -> pd.DataFrame:
    """对比各因子全样本 IC 均值与近期 IC 均值，判定 normal / decay / reversed。"""
    win = int(recent if recent is not None else THRESHOLDS["ic_recent_window"])
    rows: dict[object, dict[str, Any]] = {}
    for col in ic.columns:
        s = ic[col].dropna()
        long_mean = float(s.mean())
        near_mean = float(s.tail(win).mean())
        if long_mean > 0.0 and near_mean <= 0.0:
            status = "decay"
        elif long_mean <= 0.0 < near_mean:
            status = "reversed"
        else:
            status = "normal"
        rows[col] = {
            "full_ic": long_mean,
            "recent_ic": near_mean,
            "recent_pos_ratio": float((s.tail(win) > 0.0).mean()),
            "status": status,
        }
    return pd.DataFrame(rows).T


def psi(expected: pd.Series, actual: pd.Series, bins: int = 10) -> float:
    """群体稳定性指标 PSI：Σ (a − e) ln(a / e)。"""
    e = expected.dropna().to_numpy(dtype=float)
    a = actual.dropna().to_numpy(dtype=float)
    if len(e) < bins or len(a) < 2:
        return float("nan")
    edges = np.unique(np.quantile(e, np.linspace(0.0, 1.0, bins + 1)))
    edges[0], edges[-1] = -np.inf, np.inf
    pe = np.histogram(e, edges)[0] / len(e)
    pa = np.histogram(a, edges)[0] / len(a)
    pe = np.clip(pe, 1e-4, None)
    pa = np.clip(pa, 1e-4, None)
    return float(((pa - pe) * np.log(pa / pe)).sum())


def feature_drift(x_train: pd.DataFrame, x_now: pd.DataFrame) -> pd.DataFrame:
    rows: dict[object, dict[str, Any]] = {}
    for col in x_now.columns:
        v = psi(x_train[col], x_now[col])
        if v < float(THRESHOLDS["psi_watch"]):
            level = "stable"
        elif v < float(THRESHOLDS["psi_drift"]):
            level = "watch"
        else:
            level = "drift"
        rows[col] = {"psi": v, "status": level}
    return pd.DataFrame(rows).T


def sector_exposure(weights: pd.Series, sector: pd.Series, universe: pd.Index) -> pd.DataFrame:
    port = weights.groupby(sector.reindex(weights.index)).sum()
    bench = sector.reindex(universe).value_counts(normalize=True)
    df = pd.DataFrame({"portfolio": port, "universe_ew": bench}).fillna(0.0)
    df["active"] = df["portfolio"] - df["universe_ew"]
    return df.sort_values("active", ascending=False)


def build_alerts(  # noqa: PLR0912
    nav_m: Mapping[str, float] | None = None,
    factor_h: pd.DataFrame | None = None,
    drift: pd.DataFrame | None = None,
    exec_summary: Mapping[str, Any] | None = None,
    pipeline_ok: bool = True,
) -> list[Alert]:
    """规则化生成确定性告警（pipeline.failed、exec.reconcile 为 P1）。"""
    t = THRESHOLDS
    alerts: list[Alert] = []
    if not pipeline_ok:
        alerts.append(Alert("P1", "pipeline.failed", "流水线失败，今日不生成调仓指令"))
    if nav_m:
        cur_dd = nav_m.get("current_drawdown", 0.0)
        if cur_dd < float(t["drawdown_warn"]):
            alerts.append(Alert("P2", "nav.drawdown", f"当前回撤 {cur_dd:.1%} 超过 {float(t['drawdown_warn']):.0%}"))
        te_20 = nav_m.get("te_20", 0.0)
        if te_20 > float(t["tracking_error_max"]):
            alerts.append(Alert("P2", "nav.te", f"跟踪误差 {te_20:.1%} 偏高"))
    if factor_h is not None:
        for name, row in factor_h.iterrows():
            if str(row["status"]) == "decay":
                alerts.append(Alert("P2", f"factor.{name}", f"因子 {name} 近期 IC 转负（可能衰减）"))
    if drift is not None:
        for name, row in drift.iterrows():
            if str(row["status"]) == "drift":
                alerts.append(Alert("P2", f"drift.{name}", f"特征 {name} PSI={float(row['psi']):.2f}，分布漂移"))
    if exec_summary:
        fr = exec_summary.get("fill_rate")
        if fr is not None and np.isfinite(float(fr)) and float(fr) < float(t["fill_rate_min"]):
            alerts.append(
                Alert("P2", "exec.fill_rate", f"成交率 {float(fr):.1%} 低于 {float(t['fill_rate_min']):.0%}，次日重评")
            )
        ab = exec_summary.get("arrival_bp")
        if ab is not None and np.isfinite(float(ab)) and abs(float(ab)) > float(t["arrival_bp_max"]):
            alerts.append(
                Alert("P2", "exec.slippage", f"到达价偏差 {float(ab):.1f}bp 超过 {float(t['arrival_bp_max']):.0f}bp")
            )
        if exec_summary.get("reconciled") is False:
            alerts.append(Alert("P1", "exec.reconcile", "对账不一致：暂停交易，人工核查"))
    return alerts
