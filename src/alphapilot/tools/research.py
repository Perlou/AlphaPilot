"""Research profile 的 8 个核心工具：data.*、factor.*、backtest.run、stats.correct、research.trials。"""

from __future__ import annotations

from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import BaseModel, ConfigDict, Field
from scipy.stats import kurtosis as sp_kurtosis
from scipy.stats import skew as sp_skew

from alphapilot.core.ids import new_id
from alphapilot.data.panel import PanelDataSource
from alphapilot.quant.backtest.factor_bt import factor_quantile_backtest, factor_topn_backtest
from alphapilot.quant.dsl.canonical import canonical_form
from alphapilot.quant.dsl.evaluate import evaluate, factor_ic
from alphapilot.quant.dsl.grammar import FUNCS, MAX_WINDOW, DSLError, validate
from alphapilot.quant.dsl.lookahead import lookahead_test
from alphapilot.quant.rules.costs import CostModel
from alphapilot.quant.stats.ic import coverage as calc_coverage
from alphapilot.quant.stats.ic import ic_stats, split_half
from alphapilot.quant.stats.multiple import correct as stats_correct_fn
from alphapilot.quant.stats.performance import max_drawdown_nav, sharpe_ratio
from alphapilot.tools.context import BacktestRecord, IsDataView, ToolContext
from alphapilot.tools.errors import HoldoutViolation, ToolErrorCode
from alphapilot.tools.guards import check_holdout_backtest_precondition, mean_cs_spearman, sanitize_text
from alphapilot.tools.ledger import TrialRecord
from alphapilot.tools.models import (
    ToolAnnotationsSpec,
    ToolErrorInfo,
    ToolMeta,
    ToolResult,
    ToolSpec,
    canonical_to_wire,
)

FIELD_CATALOG: tuple[dict[str, str], ...] = (
    {"name": "open", "desc": "后复权开盘价", "unit": "CNY"},
    {"name": "high", "desc": "后复权最高价", "unit": "CNY"},
    {"name": "low", "desc": "后复权最低价", "unit": "CNY"},
    {"name": "close", "desc": "后复权收盘价", "unit": "CNY"},
    {"name": "volume", "desc": "成交量（股）", "unit": "shares"},
    {"name": "amount", "desc": "成交额", "unit": "CNY"},
    {"name": "turnover", "desc": "日换手率（成交量/流通股本）", "unit": "ratio"},
    {"name": "vwap", "desc": "后复权成交均价", "unit": "CNY"},
    {"name": "ret", "desc": "日对数/简单收益率（后复权）", "unit": "ratio"},
)

ALT_FIELD_CATALOG: tuple[dict[str, str], ...] = (
    {"name": "news_sent", "desc": "15:00 PIT 对齐新闻情绪均值（[-1, 1]，无事件为 NaN）", "unit": "score"},
    {"name": "news_cnt", "desc": "15:00 PIT 对齐当日有效新闻篇数", "unit": "count"},
    {"name": "ann_sent", "desc": "15:00 PIT 对齐公告情绪均值（[-1, 1]，无事件为 NaN）", "unit": "score"},
    {"name": "ann_cnt", "desc": "15:00 PIT 对齐当日有效公告篇数", "unit": "count"},
    {"name": "alt_sent", "desc": "15:00 PIT 对齐新闻与公告综合情绪均值（公告 1.5x 权重）", "unit": "score"},
)

FieldLiteral = Literal["open", "high", "low", "close", "volume", "amount", "turnover", "vwap", "ret"]


def _safe_float(val: float, default: float = 0.0) -> float:
    return float(val) if np.isfinite(val) else default


def _ok_result(
    tool_name: str,
    data: dict[str, Any],
    *,
    counted_trial: bool = False,
    trial_id: int | None = None,
    warnings: list[str] | None = None,
    truncated: bool = False,
) -> ToolResult:
    return ToolResult(
        ok=True,
        data=data,
        error=None,
        warnings=list(warnings) if warnings else [],
        trial_id=trial_id,
        meta=ToolMeta(tool=tool_name, counted_trial=counted_trial, truncated=truncated),
    )


def _err_result(
    tool_name: str,
    code: str,
    message: str,
    *,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> ToolResult:
    return ToolResult(
        ok=False,
        data=None,
        error=ToolErrorInfo(code=code, message=message, retryable=retryable, details=details or {}),
        warnings=[],
        trial_id=None,
        meta=ToolMeta(tool=tool_name, counted_trial=False),
    )


# ---------- 公共输出 Schema ----------


class ISMetrics(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ic: float
    icir: float
    t: float
    p: float
    n_periods: int
    ic_h1: float
    ic_h2: float
    coverage: float
    lookahead_ok: bool
    pos_ratio: float
    max_corr: float
    max_corr_with: str | None = None
    turnover: float | None = None
    sector_share: float | None = None


# ---------- 1. data.describe ----------


class DataDescribeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")


class FieldDesc(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    desc: str
    unit: str


class OperatorDesc(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    n_series: int
    has_window: bool


class DataDescribeOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    fields: list[FieldDesc]
    operators: list[OperatorDesc]
    max_window: int
    n_symbols: int
    universe: str
    is_n_days: int
    is_n_periods: int
    horizon: int
    sample_every: int
    is_synthetic: bool
    known_biases: list[str]


def _run_data_describe(ctx: ToolContext, _params: DataDescribeIn) -> ToolResult:
    view = ctx.services.data_view_factory(ctx, None)
    ops = [{"name": name, "n_series": n_s, "has_window": has_w} for name, (n_s, has_w) in sorted(FUNCS.items())]
    mounted_alt = set(view.panel_is.alt_fields.keys())
    fields = list(FIELD_CATALOG)
    fields.extend(item for item in ALT_FIELD_CATALOG if item["name"] in mounted_alt)
    data = {
        "fields": fields,
        "operators": ops,
        "max_window": MAX_WINDOW,
        "n_symbols": len(view.panel_is.codes),
        "universe": view.universe_id,
        "is_n_days": len(view.panel_is.dates),
        "is_n_periods": len(view.signal_dates),
        "horizon": ctx.horizon,
        "sample_every": ctx.sample_every,
        "is_synthetic": view.is_synthetic,
        "known_biases": list(view.known_biases),
    }
    return _ok_result("data.describe", data, truncated=view.truncated)


# ---------- 2. data.query ----------


class DataQueryIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: Literal["cross_section_dist", "sector_mean", "field_corr", "missing_rate"]
    field: FieldLiteral
    field2: FieldLiteral | None = None
    transform: Literal["raw", "rank", "zscore", "log"] = "raw"
    by: Literal["none", "sector", "size_quintile", "is_half"] = "none"


class DataQueryGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    group: str
    n_obs: int
    n_symbols_min: int
    mean: float
    std: float
    p05: float
    p25: float
    p50: float
    p75: float
    p95: float


class DataQueryOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    metric: str
    groups: list[DataQueryGroup]
    suppressed_groups: int


def _apply_transform(df: pd.DataFrame, transform: str) -> pd.DataFrame:
    if transform == "raw":
        return df
    if transform == "rank":
        return df.rank(axis=1, pct=True)
    if transform == "zscore":
        mean = df.mean(axis=1)
        std = df.std(axis=1).replace(0.0, np.nan)
        return df.sub(mean, axis=0).div(std, axis=0)
    if transform == "log":
        return pd.DataFrame(np.log1p(np.maximum(df.to_numpy(dtype=float), 0.0)), index=df.index, columns=df.columns)
    return df


def _summarize_values(group: str, arr: np.ndarray, n_symbols_min: int) -> dict[str, Any]:
    clean = arr[np.isfinite(arr)]
    if clean.size == 0:
        return {
            "group": group,
            "n_obs": 0,
            "n_symbols_min": n_symbols_min,
            "mean": 0.0,
            "std": 0.0,
            "p05": 0.0,
            "p25": 0.0,
            "p50": 0.0,
            "p75": 0.0,
            "p95": 0.0,
        }
    q = np.quantile(clean, [0.05, 0.25, 0.50, 0.75, 0.95])
    return {
        "group": group,
        "n_obs": int(clean.size),
        "n_symbols_min": int(n_symbols_min),
        "mean": float(np.mean(clean)),
        "std": float(np.std(clean)),
        "p05": float(q[0]),
        "p25": float(q[1]),
        "p50": float(q[2]),
        "p75": float(q[3]),
        "p95": float(q[4]),
    }


def _group_columns(view: IsDataView, by: str) -> list[tuple[str, pd.Index, pd.DatetimeIndex]]:
    panel = view.panel_is
    dates = panel.dates
    if by == "none":
        return [("all", panel.codes, dates)]
    if by == "sector":
        if "industry" not in panel.info.columns:
            return [("unknown", panel.codes, dates)]
        groups: list[tuple[str, pd.Index, pd.DatetimeIndex]] = []
        ind = panel.info["industry"].fillna("unknown").astype(str)
        for sec, cols in ind.groupby(ind).groups.items():
            groups.append((str(sec), pd.Index(cols), dates))
        return groups
    if by == "size_quintile":
        mkt_cap = (panel.close * panel.float_shares).median(axis=0).dropna()
        if len(mkt_cap) < 5:
            return [("Q1", panel.codes, dates)]
        ranks = mkt_cap.rank(pct=True)
        bins = pd.cut(ranks, bins=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0], labels=["Q1", "Q2", "Q3", "Q4", "Q5"])
        out: list[tuple[str, pd.Index, pd.DatetimeIndex]] = []
        for label in ("Q1", "Q2", "Q3", "Q4", "Q5"):
            cols = bins[bins == label].index
            if len(cols) > 0:
                out.append((label, pd.Index(cols), dates))
        return out
    # is_half
    mid = len(dates) // 2
    return [("H1", panel.codes, dates[:mid]), ("H2", panel.codes, dates[mid:])]


def _run_data_query(ctx: ToolContext, params: DataQueryIn) -> ToolResult:
    if params.metric == "field_corr" and params.field2 is None:
        return _err_result(
            "data.query",
            ToolErrorCode.INVALID_PARAMS,
            "metric='field_corr' 时必须提供 field2",
            retryable=True,
        )
    view = ctx.services.data_view_factory(ctx, None)
    df1 = _apply_transform(view.fields[params.field], params.transform)
    df2 = _apply_transform(view.fields[params.field2], params.transform) if params.field2 is not None else None

    eff_by = "sector" if (params.metric == "sector_mean" and params.by == "none") else params.by
    groups_out: list[dict[str, Any]] = []
    suppressed = 0

    for gname, cols, gdates in _group_columns(view, eff_by):
        n_syms = len(cols)
        if n_syms < 10:
            suppressed += 1
            continue
        sub1 = df1.loc[gdates, cols]
        if params.metric == "missing_rate":
            rates = sub1.isna().mean(axis=1).to_numpy(dtype=float)
            groups_out.append(_summarize_values(gname, rates, n_syms))
        elif params.metric == "field_corr":
            assert df2 is not None  # noqa: S101
            sub2 = df2.loc[gdates, cols]
            corrs: list[float] = []
            a1 = sub1.to_numpy(dtype=float)
            a2 = sub2.to_numpy(dtype=float)
            for i in range(a1.shape[0]):
                ok = np.isfinite(a1[i]) & np.isfinite(a2[i])
                if int(ok.sum()) < 10:
                    continue
                x1, x2 = a1[i][ok], a2[i][ok]
                if float(np.std(x1)) == 0.0 or float(np.std(x2)) == 0.0:
                    continue
                corrs.append(float(np.corrcoef(x1, x2)[0, 1]))
            groups_out.append(_summarize_values(gname, np.asarray(corrs, dtype=float), n_syms))
        elif params.metric == "sector_mean":
            cs_means = sub1.mean(axis=1, skipna=True).to_numpy(dtype=float)
            groups_out.append(_summarize_values(gname, cs_means, n_syms))
        else:
            vals = sub1.to_numpy(dtype=float).ravel()
            groups_out.append(_summarize_values(gname, vals, n_syms))

    return _ok_result(
        "data.query",
        {"metric": params.metric, "groups": groups_out, "suppressed_groups": suppressed},
        truncated=view.truncated,
    )


# ---------- 3. factor.validate ----------


class FactorValidateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expr: str = Field(min_length=1, max_length=400)


class DuplicateRef(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trial_id: int


class ValidateInfo(BaseModel):
    model_config = ConfigDict(extra="forbid")
    fields: list[str]
    funcs: list[str]
    lookback: int
    n_nodes: int


class FactorValidateOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    valid: bool
    error: str | None = None
    canonical_expr: str | None = None
    canonical_hash: str | None = None
    duplicate_of: DuplicateRef | None = None
    info: ValidateInfo | None = None


def _run_factor_validate(ctx: ToolContext, params: FactorValidateIn) -> ToolResult:
    try:
        info = validate(params.expr)
        cform = canonical_form(params.expr)
    except DSLError as exc:
        return _ok_result(
            "factor.validate",
            {
                "valid": False,
                "error": str(exc),
                "canonical_expr": None,
                "canonical_hash": None,
                "duplicate_of": None,
                "info": None,
            },
        )

    dup = ctx.ledger.find(
        canonical_hash=cform.hash,
        snapshot_id=ctx.snapshot_id,
        split_id=ctx.split.split_id,
        horizon=ctx.horizon,
        sample_every=ctx.sample_every,
        window="IS",
    )
    return _ok_result(
        "factor.validate",
        {
            "valid": True,
            "error": None,
            "canonical_expr": cform.expr,
            "canonical_hash": cform.hash,
            "duplicate_of": {"trial_id": dup.trial_id} if dup is not None else None,
            "info": {
                "fields": sorted(info.fields),
                "funcs": sorted(info.funcs),
                "lookback": info.lookback,
                "n_nodes": info.n_nodes,
            },
        },
    )


# ---------- 4. factor.evaluate ----------


class FactorEvaluateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expr: str = Field(min_length=1, max_length=400)
    hypothesis_ref: str | None = Field(default=None, max_length=64)
    note: str | None = Field(default=None, max_length=200)


class FactorEvaluateOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_id: int
    canonical_hash: str
    status: Literal["ok", "error"]
    reused: bool
    metrics: ISMetrics | None = None
    error: str | None = None


def _desensitize_corr_label(
    label: str | None,
    *,
    is_visible: bool,
    actor_kind: str,
) -> str | None:
    if label is None:
        return None
    if actor_kind == "user" or is_visible:
        return label
    return "library_factor"


def _compute_max_corr(
    ctx: ToolContext,
    view: IsDataView,
    cand_df: pd.DataFrame,
    cand_hash: str,
) -> tuple[float, str | None]:
    """计算与 production/baseline/approved 因子及本 run 已有候选的最大绝对截面相关并按 A2 脱敏。"""
    best_abs = 0.0
    best_signed = 0.0
    best_label: str | None = None
    best_visible = True

    targets = ctx.services.factor_repo.list_correlation_targets()
    for fac in targets:
        if fac.canonical_hash == cand_hash:
            continue
        try:
            other_df = evaluate(fac.expr, view.fields)
        except DSLError:
            continue
        corr = mean_cs_spearman(cand_df, other_df, view.signal_dates, view.tradable_mask)
        if abs(corr) > best_abs:
            best_abs = abs(corr)
            best_signed = corr
            best_label = fac.name
            best_visible = fac.status == "production" or fac.kind == "baseline"

    for prev in ctx.ledger.list_is_trials(run_id=ctx.run_id, status="ok"):
        if prev.canonical_hash == cand_hash:
            continue
        try:
            other_df = evaluate(prev.expr, view.fields)
        except DSLError:
            continue
        corr = mean_cs_spearman(cand_df, other_df, view.signal_dates, view.tradable_mask)
        if abs(corr) > best_abs:
            best_abs = abs(corr)
            best_signed = corr
            best_label = prev.canonical_hash[:12]
            best_visible = True

    final_label = _desensitize_corr_label(best_label, is_visible=best_visible, actor_kind=ctx.actor.kind)
    return best_signed, final_label


def _compute_factor_turnover(cand_df: pd.DataFrame, dates: pd.DatetimeIndex, mask: pd.DataFrame) -> float | None:
    sub = cand_df.reindex(dates).where(mask)
    ranks = sub.rank(axis=1, pct=True)
    if len(ranks) < 2:
        return None
    diffs = ranks.diff().abs().mean(axis=1).dropna()
    if diffs.empty:
        return None
    return float(diffs.mean())


def _run_factor_evaluate(ctx: ToolContext, params: FactorEvaluateIn) -> ToolResult:  # noqa: PLR0915
    # 1. 先校验 DSL；不合法时直接返回 E_DSL_INVALID，不预留、不扣减预算
    try:
        validate(params.expr)
        cform = canonical_form(params.expr)
    except DSLError as exc:
        return _err_result("factor.evaluate", ToolErrorCode.DSL_INVALID, str(exc), retryable=True)

    # 2. 按 IS 复用键查重（不新建 trial，不扣预算，返回 W_DUPLICATE）
    dup = ctx.ledger.find(
        canonical_hash=cform.hash,
        snapshot_id=ctx.snapshot_id,
        split_id=ctx.split.split_id,
        horizon=ctx.horizon,
        sample_every=ctx.sample_every,
        window="IS",
    )
    if dup is not None:
        if params.hypothesis_ref and hasattr(ctx.ledger, "record_hypothesis_link"):
            ctx.ledger.record_hypothesis_link(params.hypothesis_ref, dup.trial_id, reused=True)
        dup_metrics = dict(dup.metrics) if dup.metrics is not None else None
        if dup_metrics is not None and ctx.actor.kind in ("agent", "mcp-client"):
            raw_with = dup_metrics.get("max_corr_with")
            visible_names = {f.name for f in ctx.services.factor_repo.list_research_visible()}
            run_keys = {t.canonical_hash[:12] for t in ctx.ledger.list_is_trials(run_id=ctx.run_id, status="ok")}
            if isinstance(raw_with, str) and raw_with not in visible_names and raw_with not in run_keys:
                dup_metrics["max_corr_with"] = "library_factor"
        return _ok_result(
            "factor.evaluate",
            {
                "trial_id": dup.trial_id,
                "canonical_hash": cform.hash,
                "status": dup.status,
                "reused": True,
                "metrics": dup_metrics,
                "error": dup.error,
            },
            counted_trial=False,
            trial_id=dup.trial_id,
            warnings=["W_DUPLICATE"],
        )

    # 3. 原子预留预算（一旦接触数据，即使求值失败也必须写入 trial 并计入 N）
    res = ctx.ledger.reserve(ctx.run_id, 1, pool="explore", api_key_id=ctx.actor.api_key_id)
    idem_key = (
        ctx.idempotency_key
        or f"run:{ctx.run_id}:eval:{cform.hash}:{ctx.split.split_id}:{ctx.horizon}:{ctx.sample_every}"
    )

    try:
        view = ctx.services.data_view_factory(ctx, None)
    except Exception:
        # 尚未接触到评估结果就因快照/视图校验失败：归还预留
        ctx.ledger.release(res)
        raise

    status: Literal["ok", "error"] = "ok"
    metrics_dict: dict[str, Any] | None = None
    err_msg: str | None = None
    p_val: float | None = None
    icir_val: float | None = None
    n_periods = 0
    skew_val = 0.0
    kurt_val = 3.0

    try:
        cand_df = evaluate(params.expr, view.fields)
        ic_s = factor_ic(params.expr, view.fields, view.signal_dates, view.forward_returns, view.tradable_mask)
        st = ic_stats(ic_s)
        h1, h2 = split_half(ic_s)
        cov = calc_coverage(cand_df.reindex(view.signal_dates), view.tradable_mask)
        probe_idx = max(1, int(len(view.panel_is.dates) * 0.6))
        la_ok = lookahead_test(params.expr, view.fields, view.panel_is.dates[probe_idx], n_check=20)
        max_corr, max_corr_with = _compute_max_corr(ctx, view, cand_df, cform.hash)
        turnover = _compute_factor_turnover(cand_df, view.signal_dates, view.tradable_mask)

        clean_ic = ic_s.dropna().to_numpy(dtype=float)
        if clean_ic.size >= 4 and float(np.std(clean_ic)) > 0.0:
            skew_val = _safe_float(float(sp_skew(clean_ic)), 0.0)
            kurt_val = _safe_float(float(sp_kurtosis(clean_ic, fisher=False)), 3.0)

        if st.n < 3 or not np.isfinite(st.ic) or not np.isfinite(st.p):
            status = "error"
            err_msg = "有效 IC 期数不足或截面无变化，无法统计检验"
        else:
            p_val = float(st.p)
            icir_val = float(st.icir)
            n_periods = int(st.n)
            metrics_dict = {
                "ic": float(st.ic),
                "icir": float(st.icir),
                "t": float(st.t),
                "p": float(st.p),
                "n_periods": int(st.n),
                "ic_h1": _safe_float(h1.ic),
                "ic_h2": _safe_float(h2.ic),
                "coverage": _safe_float(cov),
                "lookahead_ok": bool(la_ok),
                "pos_ratio": _safe_float(st.pos),
                "max_corr": float(max_corr),
                "max_corr_with": max_corr_with,
                "turnover": turnover,
                "sector_share": None,
            }
    except Exception as exc:
        status = "error"
        err_msg = sanitize_text(str(exc), max_len=200)

    rec = TrialRecord(
        trial_id=0,
        run_id=ctx.run_id,
        tool="factor.evaluate",
        window="IS",
        canonical_hash=cform.hash,
        expr=cform.expr,
        snapshot_id=ctx.snapshot_id,
        split_id=ctx.split.split_id,
        horizon=ctx.horizon,
        sample_every=ctx.sample_every,
        status=status,
        idempotency_key=idem_key,
        created_at=ctx.clock.now_utc(),
        hypothesis_ref=params.hypothesis_ref,
        metrics=metrics_dict,
        error=err_msg,
        p_value=p_val,
        icir=icir_val,
        n_periods=n_periods,
        skew=skew_val,
        kurt=kurt_val,
        extra={
            "actor": ctx.actor.id,
            "api_key_id": ctx.actor.api_key_id,
            **({"note": sanitize_text(params.note, max_len=200)} if params.note else {}),
        },
    )
    tid = ctx.ledger.append(rec, res, idem_key)
    if params.hypothesis_ref and hasattr(ctx.ledger, "record_hypothesis_link"):
        ctx.ledger.record_hypothesis_link(params.hypothesis_ref, tid, reused=False)

    return _ok_result(
        "factor.evaluate",
        {
            "trial_id": tid,
            "canonical_hash": cform.hash,
            "status": status,
            "reused": False,
            "metrics": metrics_dict,
            "error": err_msg,
        },
        counted_trial=True,
        trial_id=tid,
        truncated=view.truncated,
    )


# ---------- 5. factor.correlate ----------


class CorrelateItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expr: str | None = Field(default=None, min_length=1, max_length=400)
    trial_id: int | None = None


class FactorCorrelateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[CorrelateItem] = Field(min_length=1, max_length=10)
    against: Literal["production", "run_candidates", "both", "items"] = "both"


class FactorCorrelateOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    labels: list[str]
    matrix: list[list[float]]
    method: Literal["mean_cs_spearman"] = "mean_cs_spearman"
    n_periods: int


def _run_factor_correlate(ctx: ToolContext, params: FactorCorrelateIn) -> ToolResult:  # noqa: PLR0912
    view = ctx.services.data_view_factory(ctx, None)
    entries: list[tuple[str, str]] = []
    seen_labels: set[str] = set()

    for item in params.items:
        if item.trial_id is not None:
            rec = ctx.ledger.get(item.trial_id)
            if rec is None or rec.window != "IS" or rec.tool != "factor.evaluate":
                return _err_result("factor.correlate", ToolErrorCode.NOT_FOUND, f"未找到 IS 试验：{item.trial_id}")
            lbl = rec.canonical_hash[:12]
            if lbl not in seen_labels:
                entries.append((lbl, rec.expr))
                seen_labels.add(lbl)
        elif item.expr is not None:
            try:
                validate(item.expr)
                cform = canonical_form(item.expr)
            except DSLError as exc:
                return _err_result("factor.correlate", ToolErrorCode.DSL_INVALID, str(exc), retryable=True)
            rec = ctx.ledger.find(
                canonical_hash=cform.hash,
                snapshot_id=ctx.snapshot_id,
                split_id=ctx.split.split_id,
                horizon=ctx.horizon,
                sample_every=ctx.sample_every,
                window="IS",
            )
            if rec is None:
                return _err_result(
                    "factor.correlate",
                    ToolErrorCode.NOT_FOUND,
                    "只能对已经评估并记录过 trial 的表达式计算相关性",
                )
            lbl = rec.canonical_hash[:12]
            if lbl not in seen_labels:
                entries.append((lbl, rec.expr))
                seen_labels.add(lbl)
        else:
            return _err_result(
                "factor.correlate",
                ToolErrorCode.INVALID_PARAMS,
                "每个 item 必须提供 expr 或 trial_id",
                retryable=True,
            )

    if params.against in ("production", "both"):
        for fac in ctx.services.factor_repo.list_research_visible():
            if fac.name not in seen_labels:
                entries.append((fac.name, fac.expr))
                seen_labels.add(fac.name)

    if params.against in ("run_candidates", "both"):
        for rec in ctx.ledger.list_is_trials(run_id=ctx.run_id, status="ok"):
            lbl = rec.canonical_hash[:12]
            if lbl not in seen_labels:
                entries.append((lbl, rec.expr))
                seen_labels.add(lbl)

    frames = [evaluate(expr, view.fields) for _, expr in entries]
    n = len(frames)
    mat: list[list[float]] = [[1.0 if i == j else 0.0 for j in range(n)] for i in range(n)]
    for i in range(n):
        for j in range(i + 1, n):
            r = mean_cs_spearman(frames[i], frames[j], view.signal_dates, view.tradable_mask)
            mat[i][j] = r
            mat[j][i] = r

    return _ok_result(
        "factor.correlate",
        {
            "labels": [lbl for lbl, _ in entries],
            "matrix": mat,
            "method": "mean_cs_spearman",
            "n_periods": len(view.signal_dates),
        },
        truncated=view.truncated,
    )


# ---------- 6. backtest.run ----------


class BacktestRunIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_id: int
    method: Literal["topn", "quantile"] = "topn"
    top_n: int = Field(default=30, ge=10, le=100)
    n_quantiles: Literal[5, 10] = 5


class BacktestRunInternalIn(BacktestRunIn):
    """internal profile 扩展输入模型：允许指定 window=HOLDOUT 与 approval_id。"""

    window: Literal["IS", "HOLDOUT"] = "IS"
    approval_id: str | None = None


class BacktestMetricsOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ann_ret: float
    ann_vol: float
    sharpe: float
    mdd: float
    turnover: float
    cost_drag: float
    quantile_returns: list[float]
    monotonic: bool


class BacktestRunOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    backtest_id: str
    trial_id: int
    bt_trial_id: int
    window: Literal["IS", "HOLDOUT"]
    metrics: BacktestMetricsOut


def _is_monotonic(vals: list[float]) -> bool:
    if len(vals) < 2 or not all(np.isfinite(vals)):
        return False
    inc = all(vals[i] <= vals[i + 1] for i in range(len(vals) - 1))
    dec = all(vals[i] >= vals[i + 1] for i in range(len(vals) - 1))
    return inc or dec


def _run_backtest_run(ctx: ToolContext, params: BacktestRunIn) -> ToolResult:  # noqa: PLR0915
    window: Literal["IS", "HOLDOUT"] = params.window if isinstance(params, BacktestRunInternalIn) else "IS"
    approval_id: str | None = params.approval_id if isinstance(params, BacktestRunInternalIn) else None

    src_trial = ctx.ledger.get(params.trial_id)
    if src_trial is None or src_trial.window != "IS" or src_trial.status != "ok":
        return _err_result(
            "backtest.run",
            ToolErrorCode.NOT_FOUND,
            f"只能对已存在且状态为 ok 的 IS 试验运行回测（trial_id={params.trial_id}）",
        )

    if window == "HOLDOUT":
        if not approval_id:
            raise HoldoutViolation(
                "HOLDOUT 回测必须提供已批准的 approval_id",
                code=ToolErrorCode.HOLDOUT_NO_APPROVAL,
            )
        check_holdout_backtest_precondition(
            ctx,
            approval_id=approval_id,
            canonical_hash=src_trial.canonical_hash,
        )

    chash = src_trial.canonical_hash
    idem_key = (
        ctx.idempotency_key
        or f"run:{ctx.run_id}:bt:{chash}:{window}:{params.method}:{params.top_n}:{params.n_quantiles}"
    )
    existing_bt = ctx.services.backtest_repo.find_by_idempotency_key(idem_key)
    if existing_bt is not None:
        return _ok_result(
            "backtest.run",
            {
                "backtest_id": existing_bt.backtest_id,
                "trial_id": existing_bt.trial_id,
                "bt_trial_id": existing_bt.bt_trial_id,
                "window": existing_bt.window,
                "metrics": existing_bt.metrics,
            },
            counted_trial=False,
            trial_id=existing_bt.bt_trial_id,
        )

    pool: Literal["explore", "post_gate"] = (
        "post_gate" if (window == "HOLDOUT" or ctx.profile == "internal") else "explore"
    )
    res = ctx.ledger.reserve(ctx.run_id, 1, pool=pool, api_key_id=ctx.actor.api_key_id)

    try:
        if window == "HOLDOUT":
            if ctx.services.holdout_view_factory is None:
                raise RuntimeError("未配置 holdout_view_factory")
            ho_view = ctx.services.holdout_view_factory(ctx)
            fields_map = ho_view.fields
            sig_dates = ho_view.signal_dates
            fwd = ho_view.forward_returns
            mask = ho_view.tradable_mask
            panel_ref = ho_view.panel_holdout
            truncated = False
        else:
            is_view = ctx.services.data_view_factory(ctx, None)
            fields_map = is_view.fields
            sig_dates = is_view.signal_dates
            fwd = is_view.forward_returns
            mask = is_view.tradable_mask
            panel_ref = is_view.panel_is
            truncated = is_view.truncated
    except Exception:
        ctx.ledger.release(res)
        raise

    factor_df = evaluate(src_trial.expr, fields_map).reindex(sig_dates).where(mask)
    sellable_df = PanelDataSource(panel_ref).sellable(sig_dates)
    periods_per_year = max(1.0, 242.0 / float(ctx.sample_every))

    q_df = factor_quantile_backtest(factor_df, fwd, n_quantiles=params.n_quantiles, min_obs=10)
    q_means = [
        _safe_float(float(q_df[g].dropna().mean())) if g in q_df.columns and not q_df[g].dropna().empty else 0.0
        for g in range(1, params.n_quantiles + 1)
    ]

    if params.method == "topn":
        bt_res = factor_topn_backtest(
            factor_df,
            fwd,
            sellable=sellable_df,
            n_top=min(params.top_n, max(1, len(panel_ref.codes))),
            cost=CostModel(),
        )
        net_ret = bt_res.returns("net").dropna()
        gross_ret = bt_res.returns("gross").dropna()
        nav = (1.0 + net_ret).cumprod()
        n_p = len(net_ret)
        ann_ret = float(nav.iloc[-1] ** (periods_per_year / n_p) - 1.0) if n_p > 0 else 0.0
        ann_vol = float(net_ret.std() * np.sqrt(periods_per_year)) if n_p > 1 else 0.0
        sr = _safe_float(sharpe_ratio(net_ret, periods=round(periods_per_year)))
        mdd = _safe_float(max_drawdown_nav(nav)) if n_p > 0 else 0.0
        to_series = bt_res.frame["turnover"].dropna()
        turnover = _safe_float(float(to_series.mean())) if not to_series.empty else 0.0
        cost_drag = _safe_float(float((gross_ret - net_ret).mean() * periods_per_year)) if n_p > 0 else 0.0
    else:
        ls = q_df["long_short"].dropna() if "long_short" in q_df.columns else pd.Series(dtype=float)
        nav = (1.0 + ls).cumprod()
        n_p = len(ls)
        ann_ret = float(nav.iloc[-1] ** (periods_per_year / n_p) - 1.0) if n_p > 0 else 0.0
        ann_vol = float(ls.std() * np.sqrt(periods_per_year)) if n_p > 1 else 0.0
        sr = _safe_float(sharpe_ratio(ls, periods=round(periods_per_year)))
        mdd = _safe_float(max_drawdown_nav(nav)) if n_p > 0 else 0.0
        turnover = 0.0
        cost_drag = 0.0

    metrics = {
        "ann_ret": _safe_float(ann_ret),
        "ann_vol": _safe_float(ann_vol),
        "sharpe": _safe_float(sr),
        "mdd": _safe_float(mdd),
        "turnover": _safe_float(turnover),
        "cost_drag": _safe_float(cost_drag),
        "quantile_returns": q_means,
        "monotonic": _is_monotonic(q_means),
    }

    trial_rec = TrialRecord(
        trial_id=0,
        run_id=ctx.run_id,
        tool="backtest.run",
        window=window,
        canonical_hash=src_trial.canonical_hash,
        expr=src_trial.expr,
        snapshot_id=ctx.snapshot_id,
        split_id=ctx.split.split_id,
        holdout_window_id=ctx.split.holdout_window_id if window == "HOLDOUT" else None,
        horizon=ctx.horizon,
        sample_every=ctx.sample_every,
        status="ok",
        idempotency_key=idem_key,
        created_at=ctx.clock.now_utc(),
        metrics=metrics,
        p_value=None,
        icir=None,
        n_periods=len(sig_dates),
        evidence_level="IS" if window == "IS" else "PSEUDO_OOS",
        contamination=None if window == "IS" else "unknown",
        extra={
            "approval_id": approval_id if window == "HOLDOUT" else None,
            "parent_trial_id": src_trial.trial_id,
            "actor": ctx.actor.id,
            "api_key_id": ctx.actor.api_key_id,
        },
    )
    bt_trial_id = ctx.ledger.append(trial_rec, res, idem_key)
    bt_id = new_id("bt")
    stored = ctx.services.backtest_repo.save(
        BacktestRecord(
            backtest_id=bt_id,
            run_id=ctx.run_id,
            trial_id=params.trial_id,
            bt_trial_id=bt_trial_id,
            window=window,
            method=params.method,
            top_n=params.top_n,
            n_quantiles=params.n_quantiles,
            idempotency_key=idem_key,
            metrics=metrics,
            nav_path=None,
        )
    )
    return _ok_result(
        "backtest.run",
        {
            "backtest_id": stored.backtest_id,
            "trial_id": stored.trial_id,
            "bt_trial_id": stored.bt_trial_id,
            "window": stored.window,
            "metrics": stored.metrics,
        },
        counted_trial=True,
        trial_id=stored.bt_trial_id,
        truncated=truncated,
    )


# ---------- 7. stats.correct ----------


class StatsCorrectIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_ids: list[int] = Field(min_length=1, max_length=200)
    watermark: int | None = Field(default=None, ge=1)


class StatsCorrectItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_id: int
    p: float
    p_holm: float
    q_bh: float
    dsr: float


class StatsCorrectOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ledger_n: int
    watermark: int
    sr_std: float
    results: list[StatsCorrectItem]


def _run_stats_correct(ctx: ToolContext, params: StatsCorrectIn) -> ToolResult:
    wm = params.watermark if params.watermark is not None else ctx.ledger.watermark()
    p_map, sr_map, n_map, skew_map, kurt_map = ctx.ledger.is_trial_maps(upto=wm)

    for tid in params.trial_ids:
        if tid not in p_map:
            return _err_result(
                "stats.correct",
                ToolErrorCode.NOT_FOUND,
                f"未找到水位线 {wm} 以内的 IS 试验：{tid}",
            )

    corr = stats_correct_fn(
        params.trial_ids,
        p_map,
        sr_map,
        n_map,
        watermark=wm,
        skew=skew_map,
        kurt=kurt_map,
    )
    items = [
        {
            "trial_id": tid,
            "p": float(p_map[tid]),
            "p_holm": _safe_float(corr.p_holm[tid], 1.0),
            "q_bh": _safe_float(corr.q_bh[tid], 1.0),
            "dsr": _safe_float(corr.dsr[tid], 0.0),
        }
        for tid in params.trial_ids
    ]
    return _ok_result(
        "stats.correct",
        {
            "ledger_n": corr.n,
            "watermark": corr.watermark,
            "sr_std": _safe_float(corr.sr_std),
            "results": items,
        },
    )


# ---------- 8. research.trials ----------


class ResearchTrialsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    canonical_hash: str | None = None
    family: str | None = None
    scope: Literal["self", "all"] = "all"
    status: Literal["ok", "error", "all"] = "ok"
    order: Literal["recent", "abs_t"] = "recent"
    limit: int = Field(default=30, ge=1, le=100)
    offset: int = Field(default=0, ge=0)


class ResearchTrialItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    trial_id: int
    expr: str
    canonical_hash: str
    family: str | None = None
    status: str
    metrics: ISMetrics | None = None
    ic_sign: Literal[-1, 0, 1]
    abs_t_bucket: Literal["<1", "1-2", "2-3", ">3"]


class ResearchTrialsOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    total: int
    items: list[ResearchTrialItem]


def _ic_sign(metrics: dict[str, Any] | None) -> Literal[-1, 0, 1]:
    if not metrics or not isinstance(metrics.get("ic"), (int, float)):
        return 0
    ic = float(metrics["ic"])
    if ic > 0:
        return 1
    if ic < 0:
        return -1
    return 0


def _abs_t_bucket(metrics: dict[str, Any] | None) -> Literal["<1", "1-2", "2-3", ">3"]:
    if not metrics or not isinstance(metrics.get("t"), (int, float)):
        return "<1"
    at = abs(float(metrics["t"]))
    if at < 1.0:
        return "<1"
    if at < 2.0:
        return "1-2"
    if at < 3.0:
        return "2-3"
    return ">3"


def _run_research_trials(ctx: ToolContext, params: ResearchTrialsIn) -> ToolResult:
    run_filter = ctx.run_id if params.scope == "self" else None
    rows = ctx.ledger.list_is_trials(
        run_id=run_filter,
        canonical_hash=params.canonical_hash,
        family=params.family,
        status=params.status,
    )
    if params.order == "abs_t":
        rows.sort(
            key=lambda r: abs(float(r.metrics["t"])) if (r.metrics and "t" in r.metrics) else -1.0,
            reverse=True,
        )
    else:
        rows.sort(key=lambda r: r.trial_id, reverse=True)

    total = len(rows)
    sliced = rows[params.offset : params.offset + params.limit]

    items: list[dict[str, Any]] = []
    for rec in sliced:
        out_metrics: dict[str, Any] | None
        if ctx.actor.kind == "agent":
            # Agent 仅拿粗粒度符号与 |t| 分档，不拿精确 IS 指标
            out_metrics = None
        elif ctx.actor.kind == "mcp-client":
            # spec v1.3.1：对 mcp-client 不返回具体 max_corr_with 名称
            if rec.metrics is not None:
                out_metrics = dict(rec.metrics)
                out_metrics["max_corr_with"] = None
            else:
                out_metrics = None
        else:
            out_metrics = dict(rec.metrics) if rec.metrics is not None else None

        items.append(
            {
                "trial_id": rec.trial_id,
                "expr": rec.expr,
                "canonical_hash": rec.canonical_hash,
                "family": rec.family,
                "status": rec.status,
                "metrics": out_metrics,
                "ic_sign": _ic_sign(rec.metrics),
                "abs_t_bucket": _abs_t_bucket(rec.metrics),
            }
        )

    return _ok_result("research.trials", {"total": total, "items": items})


def build_research_tool_specs() -> list[ToolSpec]:
    """构造 8 个研究工具的 ToolSpec（另 2 个 registry.* 在 registry_tools.py）。"""
    return [
        ToolSpec(
            name="data.describe",
            wire_name=canonical_to_wire("data.describe"),
            description="查看可用字段、DSL 算子、股票池规模与样本内（IS）期数统计；不返回任何日期与股票代码。",
            profiles=frozenset({"research"}),
            counts_trial=False,
            input_model=DataDescribeIn,
            output_model=DataDescribeOut,
            fn=_run_data_describe,
            timeout_s=10.0,
            annotations=ToolAnnotationsSpec(read_only_hint=True, idempotent_hint=True),
            free_text_fields=frozenset({"known_biases"}),
        ),
        ToolSpec(
            name="data.query",
            wire_name=canonical_to_wire("data.query"),
            description="在样本内（IS）区间上按时间聚合统计字段分布、行业均值、字段相关或缺失率（含 k-匿名保护）。",
            profiles=frozenset({"research"}),
            counts_trial=False,
            input_model=DataQueryIn,
            output_model=DataQueryOut,
            fn=_run_data_query,
            timeout_s=10.0,
            annotations=ToolAnnotationsSpec(read_only_hint=True, idempotent_hint=True),
        ),
        ToolSpec(
            name="factor.validate",
            wire_name=canonical_to_wire("factor.validate"),
            description=(
                "基于 AST 白名单校验因子 DSL 表达式、计算规范化哈希并检查 IS 账本中是否已存在重复试验（不消耗预算）。"
            ),
            profiles=frozenset({"research"}),
            counts_trial=False,
            input_model=FactorValidateIn,
            output_model=FactorValidateOut,
            fn=_run_factor_validate,
            timeout_s=10.0,
            annotations=ToolAnnotationsSpec(read_only_hint=True, idempotent_hint=True),
        ),
        ToolSpec(
            name="factor.evaluate",
            wire_name=canonical_to_wire("factor.evaluate"),
            description=(
                "在样本内（IS）求值因子 DSL、计算 Rank IC / t / p / 前视检测与相关性；"
                "每次新评估消耗 1 次 trial 预算并计入全局多重检验。"
            ),
            profiles=frozenset({"research"}),
            counts_trial=True,
            input_model=FactorEvaluateIn,
            output_model=FactorEvaluateOut,
            fn=_run_factor_evaluate,
            timeout_s=30.0,
            annotations=ToolAnnotationsSpec(read_only_hint=False, idempotent_hint=True),
            free_text_fields=frozenset({"error"}),
        ),
        ToolSpec(
            name="factor.correlate",
            wire_name=canonical_to_wire("factor.correlate"),
            description="计算已评估因子之间及与生产/基线因子的截面 Spearman 相关矩阵（只读，拒绝未评估表达式）。",
            profiles=frozenset({"research"}),
            counts_trial=False,
            input_model=FactorCorrelateIn,
            output_model=FactorCorrelateOut,
            fn=_run_factor_correlate,
            timeout_s=10.0,
            annotations=ToolAnnotationsSpec(read_only_hint=True, idempotent_hint=True),
        ),
        ToolSpec(
            name="backtest.run",
            wire_name=canonical_to_wire("backtest.run"),
            description=(
                "对已存在的 ok IS 试验运行 TopN 或分层回测（含 A 股成本与手数约束）；"
                "消耗 1 次 trial 预算，不返回带日期 NAV。"
            ),
            profiles=frozenset({"research", "internal"}),
            counts_trial=True,
            input_model=BacktestRunIn,
            internal_input_model=BacktestRunInternalIn,
            output_model=BacktestRunOut,
            fn=_run_backtest_run,
            timeout_s=120.0,
            annotations=ToolAnnotationsSpec(read_only_hint=False, idempotent_hint=True),
        ),
        ToolSpec(
            name="stats.correct",
            wire_name=canonical_to_wire("stats.correct"),
            description=(
                "按全局 IS 试验账本水位线计算 Holm、Benjamini-Hochberg 与 Deflated Sharpe Ratio（禁止传入外部 p 值）。"
            ),
            profiles=frozenset({"research"}),
            counts_trial=False,
            input_model=StatsCorrectIn,
            output_model=StatsCorrectOut,
            fn=_run_stats_correct,
            timeout_s=10.0,
            annotations=ToolAnnotationsSpec(read_only_hint=True, idempotent_hint=True),
        ),
        ToolSpec(
            name="research.trials",
            wire_name=canonical_to_wire("research.trials"),
            description="查询样本内（IS）历史试验列表；不返回任何 holdout 记录，对 Agent 与 MCP 客户端做相应脱敏。",
            profiles=frozenset({"research"}),
            counts_trial=False,
            input_model=ResearchTrialsIn,
            output_model=ResearchTrialsOut,
            fn=_run_research_trials,
            timeout_s=10.0,
            annotations=ToolAnnotationsSpec(read_only_hint=True, idempotent_hint=True),
        ),
    ]
