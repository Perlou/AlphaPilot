"""M9 多策略版本并行模拟盘 A/B 对比查询与对齐统计服务（严守 R9，不导入 quant/data/pipeline/llm）。"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Sequence
from datetime import date
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.core.ids import new_id
from alphapilot.db.audit import append_audit_async
from alphapilot.services.auth import Principal
from alphapilot.services.errors import ConflictError, NotFoundError, ValidationServiceError
from alphapilot.services.strategy_versions import list_strategy_versions

_TRADING_DAYS_PER_YEAR = 252.0
_MIN_POWER_DAYS = 60
_ACCT_ID_RE = re.compile(r"^[a-z][a-z0-9-]{2,31}$")


def _max_drawdown(navs: Sequence[float]) -> float:
    if not navs:
        return 0.0
    peak = navs[0]
    mdd = 0.0
    for v in navs:
        peak = max(peak, v)
        if peak > 0:
            dd = (v / peak) - 1.0
            mdd = min(mdd, dd)
    return mdd


def _sample_std(xs: Sequence[float]) -> float:
    n = len(xs)
    if n < 2:
        return 0.0
    mu = sum(xs) / n
    var = sum((x - mu) ** 2 for x in xs) / (n - 1)
    return math.sqrt(max(0.0, var))


def _leg_metrics(
    rebased_navs: Sequence[float],
    daily_rets: Sequence[float],
    *,
    fees: Sequence[float],
    turnovers: Sequence[float | None],
    reconciled_flags: Sequence[bool],
) -> dict[str, Any]:
    n = len(rebased_navs)
    cum_ret = (rebased_navs[-1] / rebased_navs[0] - 1.0) if n >= 1 and rebased_navs[0] > 0 else 0.0
    n_ret = len(daily_rets)
    ann_ret = (1.0 + cum_ret) ** (_TRADING_DAYS_PER_YEAR / n_ret) - 1.0 if n_ret >= 1 and (1.0 + cum_ret) > 0 else 0.0
    vol_daily = _sample_std(daily_rets)
    ann_vol = vol_daily * math.sqrt(_TRADING_DAYS_PER_YEAR)
    sharpe = (
        ((sum(daily_rets) / n_ret) / vol_daily) * math.sqrt(_TRADING_DAYS_PER_YEAR)
        if (n_ret >= 2 and vol_daily > 1e-12)
        else None
    )
    mdd = _max_drawdown(rebased_navs)
    valid_to = [float(x) for x in turnovers if x is not None]
    avg_turnover = (sum(valid_to) / len(valid_to)) if valid_to else None
    n_reconciled = sum(1 for ok in reconciled_flags if ok)

    return {
        "n_days": n,
        "cum_return": round(cum_ret, 6),
        "ann_return": round(ann_ret, 6),
        "ann_vol": round(ann_vol, 6),
        "sharpe": round(sharpe, 4) if sharpe is not None else None,
        "max_drawdown": round(mdd, 6),
        "total_fees": round(sum(fees), 2),
        "avg_turnover": round(avg_turnover, 6) if avg_turnover is not None else None,
        "reconciled_days": n_reconciled,
        "unreconciled_days": n - n_reconciled,
    }


def compute_ab_comparison(  # noqa: PLR0915
    nav_a: Sequence[dict[str, Any]],
    nav_b: Sequence[dict[str, Any]],
    *,
    account_a: dict[str, Any],
    account_b: dict[str, Any],
) -> dict[str, Any]:
    """基于共同交易日交集对 Champion (A) 与 Challenger (B) 进行对齐净值与显著性检验对比。"""
    map_a = {str(r["trade_date"]): r for r in nav_a}
    map_b = {str(r["trade_date"]): r for r in nav_b}
    common_dates = sorted(set(map_a) & set(map_b))

    warnings: list[dict[str, str]] = []
    if not common_dates:
        warnings.append(
            {
                "code": "no_common_dates",
                "message": "两个模拟盘账户尚无共同交易日记录，无法执行对齐 A/B 对比。",
            }
        )
        return {
            "champion": account_a,
            "challenger": account_b,
            "n_common_days": 0,
            "date_start": None,
            "date_end": None,
            "champion_metrics": None,
            "challenger_metrics": None,
            "spread_metrics": None,
            "warnings": warnings,
            "series": [],
        }

    base_a = float(map_a[common_dates[0]]["nav"])
    base_b = float(map_b[common_dates[0]]["nav"])
    if base_a <= 0:
        base_a = 1.0
    if base_b <= 0:
        base_b = 1.0

    rebased_a: list[float] = []
    rebased_b: list[float] = []
    rets_a: list[float] = []
    rets_b: list[float] = []
    diffs: list[float] = []
    fees_a: list[float] = []
    fees_b: list[float] = []
    to_a: list[float | None] = []
    to_b: list[float | None] = []
    rec_a: list[bool] = []
    rec_b: list[bool] = []
    series: list[dict[str, Any]] = []

    for i, d in enumerate(common_dates):
        ra = map_a[d]
        rb = map_b[d]
        na = float(ra["nav"]) / base_a
        nb = float(rb["nav"]) / base_b
        rebased_a.append(na)
        rebased_b.append(nb)
        fees_a.append(float(ra.get("fees") or 0.0))
        fees_b.append(float(rb.get("fees") or 0.0))
        to_a.append(float(ra["turnover"]) if ra.get("turnover") is not None else None)
        to_b.append(float(rb["turnover"]) if rb.get("turnover") is not None else None)
        rec_a.append(bool(ra.get("reconciled", True)))
        rec_b.append(bool(rb.get("reconciled", True)))

        if i > 0:
            da = (na / rebased_a[i - 1] - 1.0) if rebased_a[i - 1] > 0 else 0.0
            db = (nb / rebased_b[i - 1] - 1.0) if rebased_b[i - 1] > 0 else 0.0
            rets_a.append(da)
            rets_b.append(db)
            diff_d = db - da
            diffs.append(diff_d)
        else:
            diff_d = 0.0

        spread_nav = (nb / na) if na > 0 else 1.0
        bench_nav_raw = ra.get("bench_nav") or rb.get("bench_nav")
        series.append(
            {
                "trade_date": d,
                "champion_nav": round(na, 6),
                "challenger_nav": round(nb, 6),
                "spread_nav": round(spread_nav, 6),
                "daily_diff": round(diff_d, 6),
                "bench_nav": round(float(bench_nav_raw), 6) if bench_nav_raw is not None else None,
            }
        )

    champ_m = _leg_metrics(rebased_a, rets_a, fees=fees_a, turnovers=to_a, reconciled_flags=rec_a)
    chall_m = _leg_metrics(rebased_b, rets_b, fees=fees_b, turnovers=to_b, reconciled_flags=rec_b)

    n_diff = len(diffs)
    mean_diff = (sum(diffs) / n_diff) if n_diff > 0 else 0.0
    std_diff = _sample_std(diffs)
    ann_excess = mean_diff * _TRADING_DAYS_PER_YEAR
    te = std_diff * math.sqrt(_TRADING_DAYS_PER_YEAR)
    ir = (ann_excess / te) if (n_diff >= 2 and te > 1e-12) else None
    t_stat = (mean_diff / (std_diff / math.sqrt(n_diff))) if (n_diff >= 2 and std_diff > 1e-12) else None
    p_value = math.erfc(abs(t_stat) / math.sqrt(2.0)) if t_stat is not None else None
    win_rate = (sum(1 for x in diffs if x > 0.0) / n_diff) if n_diff > 0 else None

    spread_m = {
        "cum_excess_return": round(chall_m["cum_return"] - champ_m["cum_return"], 6),
        "ann_excess_return": round(ann_excess, 6),
        "tracking_error": round(te, 6),
        "information_ratio": round(ir, 4) if ir is not None else None,
        "paired_t_stat": round(t_stat, 4) if t_stat is not None else None,
        "p_value": round(p_value, 6) if p_value is not None else None,
        "daily_win_rate": round(win_rate, 4) if win_rate is not None else None,
        "max_drawdown_diff": round(chall_m["max_drawdown"] - champ_m["max_drawdown"], 6),
        "fee_diff": round(chall_m["total_fees"] - champ_m["total_fees"], 2),
        "n_return_obs": n_diff,
    }

    if len(common_dates) < _MIN_POWER_DAYS:
        warnings.append(
            {
                "code": "low_statistical_power",
                "message": (
                    f"共同交易日仅 {len(common_dates)} 天（少于 {_MIN_POWER_DAYS} 天），"
                    "A/B 收益差异统计功效偏低，禁止仅凭短期模拟盘表现草率切换生产策略。"
                ),
            }
        )
    if champ_m["unreconciled_days"] > 0 or chall_m["unreconciled_days"] > 0:
        warnings.append(
            {
                "code": "unreconciled_days_present",
                "message": (
                    f"存在未通过每日对账的交易日（Champion: {champ_m['unreconciled_days']} 天，"
                    f"Challenger: {chall_m['unreconciled_days']} 天），请先排查对账差异。"
                ),
            }
        )

    return {
        "champion": account_a,
        "challenger": account_b,
        "n_common_days": len(common_dates),
        "date_start": common_dates[0],
        "date_end": common_dates[-1],
        "champion_metrics": champ_m,
        "challenger_metrics": chall_m,
        "spread_metrics": spread_m,
        "warnings": warnings,
        "series": series,
    }


def _make_ab_account_id(exp_id: str, leg: Literal["a", "b"]) -> str:
    # 满足 paper_accounts.id CHECK (id ~ '^[a-z][a-z0-9-]{2,31}$')
    suffix = re.sub(r"[^a-z0-9]", "", exp_id.lower())[-10:]
    return f"ab-{suffix}-{leg}"


class PaperAbQueryService:
    """面向 API 与控制台的策略版本与并行模拟盘 A/B 实验服务（R9 安全）。"""

    async def list_strategy_versions(self, session: AsyncSession, *, limit: int = 50) -> dict[str, Any]:
        items = await list_strategy_versions(session, limit=limit)
        return {"items": items}

    async def list_experiments(self, session: AsyncSession, *, limit: int = 50) -> dict[str, Any]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT e.id, e.name, e.champion_account_id, e.challenger_account_id,
                           e.champion_sv_id, e.challenger_sv_id, e.mode, e.status, e.notes,
                           e.created_by, e.created_at, e.updated_at,
                           sv_a.seq AS champion_sv_seq, sv_a.name AS champion_sv_name,
                           sv_b.seq AS challenger_sv_seq, sv_b.name AS challenger_sv_name
                      FROM ap.paper_ab_experiments e
                      JOIN ap.strategy_versions sv_a ON sv_a.id = e.champion_sv_id
                      JOIN ap.strategy_versions sv_b ON sv_b.id = e.challenger_sv_id
                     ORDER BY e.created_at DESC
                     LIMIT :lim
                    """
                ),
                {"lim": max(1, min(limit, 100))},
            )
        ).all()
        return {
            "items": [
                {
                    "id": str(r.id),
                    "name": str(r.name),
                    "champion_account_id": str(r.champion_account_id),
                    "challenger_account_id": str(r.challenger_account_id),
                    "champion_sv_id": str(r.champion_sv_id),
                    "champion_sv_seq": int(r.champion_sv_seq),
                    "champion_sv_name": str(r.champion_sv_name),
                    "challenger_sv_id": str(r.challenger_sv_id),
                    "challenger_sv_seq": int(r.challenger_sv_seq),
                    "challenger_sv_name": str(r.challenger_sv_name),
                    "mode": str(r.mode),
                    "status": str(r.status),
                    "notes": str(r.notes or ""),
                    "created_by": str(r.created_by),
                    "created_at": r.created_at.isoformat(),
                    "updated_at": r.updated_at.isoformat(),
                }
                for r in rows
            ]
        }

    async def create_experiment(
        self,
        session: AsyncSession,
        *,
        name: str,
        champion_sv_id: str,
        challenger_sv_id: str,
        mode: Literal["forward", "replay"] = "forward",
        initial_cash: float = 1_000_000.0,
        notes: str = "",
        principal: Principal,
        champion_account_id: str | None = None,
        challenger_account_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = name.strip()
        if len(clean_name) < 2:
            raise ValidationServiceError("实验名称至少需要 2 个字符")
        if initial_cash <= 0:
            raise ValidationServiceError("初始资金必须大于 0")
        if champion_sv_id == challenger_sv_id:
            raise ValidationServiceError("Champion 与 Challenger 必须是不同的 strategy_version_id")

        sv_rows = (
            await session.execute(
                text("SELECT id, seq, name FROM ap.strategy_versions WHERE id IN (:a, :b)"),
                {"a": champion_sv_id, "b": challenger_sv_id},
            )
        ).all()
        sv_map = {str(r.id): (int(r.seq), str(r.name)) for r in sv_rows}
        if champion_sv_id not in sv_map:
            raise NotFoundError(f"未找到 Champion 策略版本：{champion_sv_id}")
        if challenger_sv_id not in sv_map:
            raise NotFoundError(f"未找到 Challenger 策略版本：{challenger_sv_id}")

        exp_id = new_id("ab")
        acct_a = (champion_account_id or _make_ab_account_id(exp_id, "a")).strip().lower()
        acct_b = (challenger_account_id or _make_ab_account_id(exp_id, "b")).strip().lower()
        if acct_a == acct_b:
            raise ValidationServiceError("Champion 与 Challenger 模拟盘账户 ID 不能相同")
        for aid in (acct_a, acct_b):
            if not _ACCT_ID_RE.match(aid):
                raise ValidationServiceError(f"模拟盘账户 ID 格式非法：{aid!r}（需匹配 ^[a-z][a-z0-9-]{{2,31}}$）")

        cost_json = json.dumps({"slippage": 0.001, "commission_rate": 0.0003})
        try:
            for aid, sv_id, leg_label in (
                (acct_a, champion_sv_id, f"{clean_name} · Champion (v{sv_map[champion_sv_id][0]})"),
                (acct_b, challenger_sv_id, f"{clean_name} · Challenger (v{sv_map[challenger_sv_id][0]})"),
            ):
                await session.execute(
                    text(
                        """
                        INSERT INTO ap.paper_accounts (
                          id, name, mode, strategy_version_id, initial_cash, cash,
                          cost_model, pin_strategy_version, status
                        ) VALUES (
                          :id, :name, :mode, :sv, :cash, :cash,
                          CAST(:cm AS jsonb), true, 'active'
                        )
                        """
                    ),
                    {
                        "id": aid,
                        "name": leg_label,
                        "mode": mode,
                        "sv": sv_id,
                        "cash": initial_cash,
                        "cm": cost_json,
                    },
                )

            await session.execute(
                text(
                    """
                    INSERT INTO ap.paper_ab_experiments (
                      id, name, champion_account_id, challenger_account_id,
                      champion_sv_id, challenger_sv_id, mode, status, notes, created_by
                    ) VALUES (
                      :id, :name, :acct_a, :acct_b, :sv_a, :sv_b, :mode, 'active', :notes, :actor
                    )
                    """
                ),
                {
                    "id": exp_id,
                    "name": clean_name,
                    "acct_a": acct_a,
                    "acct_b": acct_b,
                    "sv_a": champion_sv_id,
                    "sv_b": challenger_sv_id,
                    "mode": mode,
                    "notes": notes.strip(),
                    "actor": principal.user_id,
                },
            )
        except IntegrityError as exc:
            raise ConflictError(f"创建 A/B 实验冲突（账户 ID 可能已存在）：{acct_a} / {acct_b}") from exc

        await append_audit_async(
            session,
            actor=principal.user_id,
            action="paper.ab.create",
            subject=f"paper_ab:{exp_id}",
            after={
                "experiment_id": exp_id,
                "name": clean_name,
                "champion_account_id": acct_a,
                "challenger_account_id": acct_b,
                "champion_sv_id": champion_sv_id,
                "challenger_sv_id": challenger_sv_id,
                "mode": mode,
            },
            request_id=request_id,
        )

        return {
            "id": exp_id,
            "name": clean_name,
            "champion_account_id": acct_a,
            "challenger_account_id": acct_b,
            "champion_sv_id": champion_sv_id,
            "champion_sv_seq": sv_map[champion_sv_id][0],
            "champion_sv_name": sv_map[champion_sv_id][1],
            "challenger_sv_id": challenger_sv_id,
            "challenger_sv_seq": sv_map[challenger_sv_id][0],
            "challenger_sv_name": sv_map[challenger_sv_id][1],
            "mode": mode,
            "status": "active",
            "notes": notes.strip(),
            "created_by": principal.user_id,
        }

    async def _load_account_info(self, session: AsyncSession, account_id: str) -> dict[str, Any]:
        row = (
            await session.execute(
                text(
                    """
                    SELECT a.id, a.name, a.mode, a.strategy_version_id, a.initial_cash, a.cash,
                           a.last_trade_date, a.pin_strategy_version, a.status,
                           sv.seq AS sv_seq, sv.name AS sv_name
                      FROM ap.paper_accounts a
                      JOIN ap.strategy_versions sv ON sv.id = a.strategy_version_id
                     WHERE a.id = :aid
                    """
                ),
                {"aid": account_id},
            )
        ).first()
        if row is None:
            raise NotFoundError(f"未找到模拟盘账户：{account_id}")
        return {
            "id": str(row.id),
            "name": str(row.name),
            "mode": str(row.mode),
            "strategy_version_id": str(row.strategy_version_id),
            "strategy_version_seq": int(row.sv_seq),
            "strategy_version_name": str(row.sv_name),
            "pin_strategy_version": bool(row.pin_strategy_version),
            "initial_cash": float(row.initial_cash),
            "cash": float(row.cash),
            "last_trade_date": row.last_trade_date.isoformat() if row.last_trade_date else None,
            "status": str(row.status),
        }

    async def _load_nav_rows(
        self,
        session: AsyncSession,
        account_id: str,
        *,
        since: date | None = None,
    ) -> list[dict[str, Any]]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT trade_date, nav, bench_nav, daily_ret, fees, turnover, reconciled
                      FROM ap.nav_daily
                     WHERE account_id = :aid
                       AND (CAST(:since AS date) IS NULL OR trade_date >= :since)
                     ORDER BY trade_date ASC
                    """
                ),
                {"aid": account_id, "since": since},
            )
        ).all()
        return [
            {
                "trade_date": r.trade_date.isoformat(),
                "nav": float(r.nav),
                "bench_nav": float(r.bench_nav) if r.bench_nav is not None else None,
                "daily_ret": float(r.daily_ret) if r.daily_ret is not None else None,
                "fees": float(r.fees),
                "turnover": float(r.turnover) if r.turnover is not None else None,
                "reconciled": bool(r.reconciled),
            }
            for r in rows
        ]

    async def compare_accounts(
        self,
        session: AsyncSession,
        *,
        account_a: str,
        account_b: str,
        since: date | None = None,
    ) -> dict[str, Any]:
        if account_a == account_b:
            raise ValidationServiceError("A/B 对比的两个模拟盘账户不能相同")
        info_a = await self._load_account_info(session, account_a)
        info_b = await self._load_account_info(session, account_b)
        nav_a = await self._load_nav_rows(session, account_a, since=since)
        nav_b = await self._load_nav_rows(session, account_b, since=since)
        return compute_ab_comparison(nav_a, nav_b, account_a=info_a, account_b=info_b)


__all__ = ["PaperAbQueryService", "compute_ab_comparison"]
