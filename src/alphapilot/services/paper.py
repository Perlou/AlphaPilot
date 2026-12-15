"""模拟盘持久化运行、历史回放、每日对账与确定性 Kill-Switch 服务（ROADMAP M6、spec §5.4/§5.7/§6.2）。

注意：本模块引入 pipeline / quant / data / trading，仅供 worker 与 cli 调用，绝不由 alphapilot.api 导入（遵守 R9）。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from dataclasses import asdict, dataclass, fields
from datetime import UTC, date, datetime
from typing import Any, Literal

import pandas as pd
import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.core.errors import PipelineError, SealedWindowError, SyntheticDataForbidden
from alphapilot.core.ids import new_id
from alphapilot.data.panel import FactorPanel, PanelDataSource
from alphapilot.db.audit import append_audit_async
from alphapilot.db.engine import pg_notify_async
from alphapilot.pipeline.strategy_version import (
    BuiltinFactorRow,
    DailyOutcome,
    StrategyVersionSpec,
    run_daily,
)
from alphapilot.quant.config import StrategyConfig
from alphapilot.quant.dsl.compile import DslFactorRow
from alphapilot.services.auth import Principal, has_role
from alphapilot.services.errors import ForbiddenError, NotFoundError
from alphapilot.services.strategy_versions import (
    ensure_initial_strategy_version,
    get_active_strategy_version,
)
from alphapilot.trading.contracts import to_exchange_symbol
from alphapilot.trading.gateways.paper import PaperState
from alphapilot.trading.models import Direction, PositionData
from alphapilot.trading.risk import RiskState

_STATUS_MAP: dict[str, str] = {
    "全部成交": "ALL_TRADED",
    "部分成交": "PART_TRADED",
    "已撤销": "CANCELLED",
    "拒单": "REJECTED",
    "风控拒绝": "REJECTED",
    "未成交": "NOT_TRADED",
}


@dataclass(frozen=True)
class PaperDaySummary:
    """单日模拟盘执行结果摘要。"""

    pipeline_run_id: str
    account_id: str
    trade_date: date
    exec_date: date | None
    mode: Literal["forward", "replay"]
    status: str
    reused_idempotent: bool
    reconciled: bool
    kill_switch_engaged: bool
    equity: float
    cash: float
    nav: float
    daily_ret: float | None
    n_orders: int
    n_trades: int
    n_positions: int
    strategy_version_id: str


def _parse_strategy_config(config_yaml: str) -> StrategyConfig:
    raw = yaml.safe_load(config_yaml) or {}
    if not isinstance(raw, dict):
        return StrategyConfig()
    known = {f.name for f in fields(StrategyConfig)}
    filtered = {k: v for k, v in raw.items() if k in known}
    if "factors" in filtered:
        filtered["factors"] = tuple(filtered["factors"])
    return StrategyConfig(**filtered)


def _row_to_strategy_spec(row: dict[str, Any]) -> StrategyVersionSpec:
    cfg = _parse_strategy_config(str(row["config_yaml"]))
    fset: list[DslFactorRow | BuiltinFactorRow] = []
    for item in row.get("factor_set") or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("kind")) == "dsl":
            fset.append(
                DslFactorRow(
                    name=str(item["name"]),
                    expr=str(item["expr"]),
                    canonical_hash=str(item["canonical_hash"]),
                    canonical_version=int(item.get("canonical_version", 1)),
                    family=str(item.get("family") or ""),
                    description=str(item.get("description") or ""),
                    factor_id=int(item["factor_id"]) if item.get("factor_id") is not None else None,
                )
            )
        else:
            fset.append(BuiltinFactorRow(name=str(item["name"])))
    return StrategyVersionSpec(
        id=str(row["id"]),
        seq=int(row["seq"]),
        factor_set=tuple(fset),
        config=cfg,
        config_hash=str(row["config_hash"]),
        effective_from=date.fromisoformat(str(row["effective_from"])),
    )


async def load_strategy_version_spec(
    session: AsyncSession,
    *,
    strategy_version_id: str | None = None,
) -> StrategyVersionSpec:
    """加载指定或当前活跃策略版本，并转换为可供 run_daily/compile_to_factor 使用的不可变规格。"""
    if strategy_version_id is None:
        sv_dict = await get_active_strategy_version(session)
        if sv_dict is None:
            sv_dict = await ensure_initial_strategy_version(session)
        return _row_to_strategy_spec(sv_dict)

    row = (
        await session.execute(
            text("SELECT * FROM ap.strategy_versions WHERE id = :id"),
            {"id": strategy_version_id},
        )
    ).first()
    if row is None:
        raise NotFoundError(f"未找到策略版本：{strategy_version_id}")
    return _row_to_strategy_spec(
        {
            "id": str(row.id),
            "seq": int(row.seq),
            "factor_set": list(row.factor_set) if isinstance(row.factor_set, list) else [],
            "config_yaml": str(row.config_yaml),
            "config_hash": str(row.config_hash),
            "effective_from": row.effective_from.isoformat(),
        }
    )


async def _upsert_alert(
    session: AsyncSession,
    *,
    fingerprint: str,
    severity: Literal["P1", "P2", "P3"],
    source: Literal["risk", "pipeline", "monitor", "job", "data", "audit"],
    title: str,
    detail: str,
    evidence: dict[str, Any],
    trade_date: date,
) -> None:
    """按未解决指纹幂等写入或累增告警。"""
    existing = (
        await session.execute(
            text(
                """
                SELECT id FROM ap.alerts
                 WHERE fingerprint = :fp AND status <> 'resolved'
                 LIMIT 1
                """
            ),
            {"fp": fingerprint},
        )
    ).first()
    if existing is not None:
        await session.execute(
            text(
                """
                UPDATE ap.alerts
                   SET count = count + 1,
                       last_seen = now(),
                       detail = :detail,
                       evidence = CAST(:ev AS jsonb)
                 WHERE id = :id
                """
            ),
            {
                "id": int(existing.id),
                "detail": detail,
                "ev": json.dumps(evidence, ensure_ascii=False, default=str),
            },
        )
        return
    await session.execute(
        text(
            """
            INSERT INTO ap.alerts (fingerprint, severity, status, source, title, detail, evidence, trade_date)
            VALUES (:fp, CAST(:sev AS ap.alert_severity), 'open', :src, :title, :detail, CAST(:ev AS jsonb), :td)
            """
        ),
        {
            "fp": fingerprint,
            "sev": severity,
            "src": source,
            "title": title,
            "detail": detail,
            "ev": json.dumps(evidence, ensure_ascii=False, default=str),
            "td": trade_date,
        },
    )


async def engage_deterministic_kill_switch(
    session: AsyncSession,
    *,
    reason: str,
    trade_date: date,
    fingerprint: str,
    title: str,
    evidence: dict[str, Any],
    scope: str = "global",
    actor: str = "system:risk",
) -> None:
    """P1 确定性风控触发：写 P1 告警 + 同步激活 kill-switch + 写审计日志（绝不经过 LLM，R7）。"""
    await _upsert_alert(
        session,
        fingerprint=fingerprint,
        severity="P1",
        source="risk",
        title=title,
        detail=reason,
        evidence=evidence,
        trade_date=trade_date,
    )
    await session.execute(
        text("SELECT ap.engage_kill_switch(:sc, :reason, :actor)"),
        {"sc": scope, "reason": reason, "actor": actor},
    )
    await append_audit_async(
        session,
        actor=actor,
        action="kill_switch.engage_p1",
        subject=f"kill_switch:{scope}",
        after={"engaged": True, "reason": reason, "trade_date": trade_date.isoformat(), "fingerprint": fingerprint},
    )


class PaperTradingService:
    """持久化模拟盘运行、历史回放、对账与确定性 Kill-Switch 服务。"""

    def __init__(self, *, max_daily_loss_pct: float = 0.05) -> None:
        self.max_daily_loss_pct = max_daily_loss_pct

    async def ensure_account(
        self,
        session: AsyncSession,
        *,
        account_id: str = "paper-main",
        name: str = "主模拟盘账户",
        mode: Literal["forward", "replay"] = "forward",
        strategy_version_id: str | None = None,
        initial_cash: float = 1_000_000.0,
        pin_strategy_version: bool = False,
    ) -> dict[str, Any]:
        row = (
            await session.execute(
                text("SELECT * FROM ap.paper_accounts WHERE id = :id"),
                {"id": account_id},
            )
        ).first()
        if row is not None:
            return {
                "id": str(row.id),
                "name": str(row.name),
                "mode": str(row.mode),
                "strategy_version_id": str(row.strategy_version_id),
                "initial_cash": float(row.initial_cash),
                "cash": float(row.cash),
                "last_trade_date": row.last_trade_date,
                "pin_strategy_version": bool(getattr(row, "pin_strategy_version", False)),
                "status": str(row.status),
            }

        sv = await load_strategy_version_spec(session, strategy_version_id=strategy_version_id)
        cost_json = {"slippage": sv.config.slippage, "commission_rate": 0.0003}
        await session.execute(
            text(
                """
                INSERT INTO ap.paper_accounts (
                  id, name, mode, strategy_version_id, initial_cash, cash,
                  cost_model, pin_strategy_version, status
                ) VALUES (
                  :id, :name, :mode, :sv, :init_cash, :init_cash,
                  CAST(:cm AS jsonb), :pin, 'active'
                )
                """
            ),
            {
                "id": account_id,
                "name": name,
                "mode": mode,
                "sv": sv.id,
                "init_cash": initial_cash,
                "cm": json.dumps(cost_json),
                "pin": bool(pin_strategy_version),
            },
        )
        return {
            "id": account_id,
            "name": name,
            "mode": mode,
            "strategy_version_id": sv.id,
            "initial_cash": initial_cash,
            "cash": initial_cash,
            "last_trade_date": None,
            "pin_strategy_version": bool(pin_strategy_version),
            "status": "active",
        }

    async def check_and_audit_replay_window(
        self,
        session: AsyncSession,
        *,
        start_date: date,
        end_date: date,
        snapshot_id: str,
        is_synthetic: bool,
        strategy_version_id: str,
        actor: Principal,
        allow_sealed_window: bool = False,
        split_id: str | None = None,
    ) -> str:
        """校验 replay 区间是否触及封存窗口（spec §5.7），合规时写 paper_replay trial 与审计。"""
        srow = (
            await session.execute(
                text(
                    "SELECT * FROM ap.splits WHERE id = :sid"
                    if split_id
                    else "SELECT * FROM ap.splits ORDER BY created_at DESC LIMIT 1"
                ),
                {"sid": split_id} if split_id else {},
            )
        ).first()
        if srow is None:
            return "FORWARD"

        # 判断触及的最敏感封存窗口：RESERVED > HOLDOUT > IS > FORWARD
        touches_reserved = end_date > srow.holdout_end and start_date <= srow.data_end
        touches_holdout = start_date <= srow.holdout_end and end_date >= srow.holdout_start
        touches_is = start_date <= srow.is_end and end_date >= srow.is_start

        if not (touches_reserved or touches_holdout or touches_is):
            return "FORWARD"

        sensitive: Literal["RESERVED", "HOLDOUT", "IS"] = (
            "RESERVED" if touches_reserved else ("HOLDOUT" if touches_holdout else "IS")
        )
        if not allow_sealed_window:
            raise SealedWindowError(
                f"回放区间 {start_date}~{end_date} 与封存窗口 {sensitive} 重叠；"
                "默认仅允许 FORWARD 区间，需 admin 显式传入 --allow-sealed-window"
            )
        if not has_role(actor.role, "admin"):
            raise ForbiddenError("回放封存窗口需要 admin 角色授权")

        expr_label = f"paper_replay:{strategy_version_id}:{start_date}:{end_date}"
        chash = hashlib.sha256(expr_label.encode("utf-8")).hexdigest()
        idem_key = f"paper_replay:{strategy_version_id}:{snapshot_id}:{srow.id}:{start_date}:{end_date}:{actor.user_id}"
        ho_win_id = str(srow.holdout_window_id) if (touches_holdout or sensitive == "HOLDOUT") else None
        ev_level = "IS" if sensitive == "IS" else "PSEUDO_OOS"
        contam = None if sensitive == "IS" else ("unknown" if is_synthetic else "full")

        await session.execute(
            text(
                """
                INSERT INTO ap.trials (
                  run_id, actor, tool, "window", range_start, range_end,
                  split_id, holdout_window_id, expr, canonical_expr, canonical_hash, canonical_version,
                  snapshot_id, horizon, sample_every, status, evidence_level, contamination,
                  idempotency_key, metrics
                ) VALUES (
                  NULL, :actor, 'paper_replay', CAST(:win AS ap.trial_window), :rs, :re,
                  :sid, :hwid, :expr, :expr, :chash, 1,
                  :snap, 5, 5, 'ok', CAST(:evl AS ap.evidence_level), :contam,
                  :idem, CAST(:metrics AS jsonb)
                )
                ON CONFLICT (idempotency_key) DO NOTHING
                """
            ),
            {
                "actor": actor.user_id,
                "win": sensitive,
                "rs": start_date,
                "re": end_date,
                "sid": str(srow.id),
                "hwid": ho_win_id,
                "expr": expr_label,
                "chash": chash,
                "snap": snapshot_id,
                "evl": ev_level,
                "contam": contam,
                "idem": idem_key,
                "metrics": json.dumps({"strategy_version_id": strategy_version_id, "actor": actor.user_id}),
            },
        )
        await append_audit_async(
            session,
            actor=actor.user_id,
            action="paper.replay_sealed_window",
            subject=f"strategy_version:{strategy_version_id}",
            after={
                "window": sensitive,
                "range_start": start_date.isoformat(),
                "range_end": end_date.isoformat(),
                "snapshot_id": snapshot_id,
                "split_id": str(srow.id),
            },
        )
        return sensitive

    async def _load_state_before(
        self,
        session: AsyncSession,
        *,
        account_id: str,
        trade_date: date,
        initial_cash: float,
        ks_engaged: bool,
        ks_reason: str | None,
    ) -> tuple[PaperState, float | None]:
        """从最近一个早于 trade_date 的对账日恢复账户状态（支持重跑时回到当日之前确定性状态）。"""
        prev_nav = (
            await session.execute(
                text(
                    """
                    SELECT trade_date, cash, equity, nav
                      FROM ap.nav_daily
                     WHERE account_id = :acc AND trade_date < :td
                     ORDER BY trade_date DESC
                     LIMIT 1
                    """
                ),
                {"acc": account_id, "td": trade_date},
            )
        ).first()

        if prev_nav is None:
            return (
                PaperState(
                    account_id=account_id,
                    trade_date=trade_date,
                    cash=initial_cash,
                    positions=[],
                    risk=RiskState(halted=ks_engaged, halt_reason=ks_reason or ""),
                ),
                None,
            )

        prev_td = prev_nav.trade_date
        pos_rows = (
            await session.execute(
                text(
                    """
                    SELECT symbol, volume, yd_volume, avg_price, realized_pnl
                      FROM ap.positions_daily
                     WHERE account_id = :acc AND trade_date = :ptd AND volume > 0
                    """
                ),
                {"acc": account_id, "ptd": prev_td},
            )
        ).all()
        positions = [
            PositionData(
                symbol=str(r.symbol),
                direction=Direction.LONG,
                volume=float(r.volume),
                yd_volume=float(r.volume),  # 次日开盘前，前一交易日全部持仓均为可卖昨仓
                price=float(r.avg_price),
                realized_pnl=float(r.realized_pnl),
            )
            for r in pos_rows
        ]
        return (
            PaperState(
                account_id=account_id,
                trade_date=prev_td,
                cash=float(prev_nav.cash),
                positions=positions,
                risk=RiskState(halted=ks_engaged, halt_reason=ks_reason or ""),
            ),
            float(prev_nav.equity),
        )

    async def run_day(  # noqa: PLR0912, PLR0915
        self,
        session: AsyncSession,
        *,
        account_id: str,
        trade_date: date,
        mode: Literal["forward", "replay"],
        panel: FactorPanel,
        snapshot_id: str | None = None,
        strategy_version_id: str | None = None,
        job_id: int | None = None,
        initial_cash: float = 1_000_000.0,
    ) -> PaperDaySummary:
        """执行单日模拟盘 7 步流程并落库（幂等可重入 + 确定性 Kill-Switch）。"""
        if mode == "forward" and panel.is_synthetic:
            raise SyntheticDataForbidden("forward 模式禁止在合成数据快照上运行模拟盘")

        acc = await self.ensure_account(
            session,
            account_id=account_id,
            mode=mode,
            strategy_version_id=strategy_version_id,
            initial_cash=initial_cash,
        )
        sv = await load_strategy_version_spec(
            session,
            strategy_version_id=strategy_version_id or str(acc["strategy_version_id"]),
        )

        # 1. 幂等检查：若 (account_id, trade_date) 已经 succeeded，直接复用返回（Worker 崩溃重跑零重复）
        existing_pl = (
            await session.execute(
                text(
                    """
                    SELECT id, status::text AS status, strategy_version_id
                      FROM ap.pipeline_runs
                     WHERE account_id = :acc AND trade_date = :td
                    """
                ),
                {"acc": account_id, "td": trade_date},
            )
        ).first()
        if existing_pl is not None and str(existing_pl.status) == "succeeded":
            nav_row = (
                await session.execute(
                    text(
                        """
                        SELECT cash, equity, nav, daily_ret, n_positions, reconciled
                          FROM ap.nav_daily
                         WHERE account_id = :acc AND trade_date = :td
                        """
                    ),
                    {"acc": account_id, "td": trade_date},
                )
            ).first()
            ord_cnt = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM ap.orders WHERE account_id = :acc AND trade_date = :td"),
                        {"acc": account_id, "td": trade_date},
                    )
                ).scalar_one()
            )
            trd_cnt = int(
                (
                    await session.execute(
                        text("SELECT count(*) FROM ap.trades WHERE account_id = :acc AND trade_date = :td"),
                        {"acc": account_id, "td": trade_date},
                    )
                ).scalar_one()
            )
            return PaperDaySummary(
                pipeline_run_id=str(existing_pl.id),
                account_id=account_id,
                trade_date=trade_date,
                exec_date=trade_date,
                mode=mode,
                status="succeeded",
                reused_idempotent=True,
                reconciled=bool(nav_row.reconciled) if nav_row is not None else True,
                kill_switch_engaged=False,
                equity=float(nav_row.equity) if nav_row is not None else float(acc["cash"]),
                cash=float(nav_row.cash) if nav_row is not None else float(acc["cash"]),
                nav=float(nav_row.nav) if nav_row is not None else 1.0,
                daily_ret=float(nav_row.daily_ret) if (nav_row is not None and nav_row.daily_ret is not None) else None,
                n_orders=ord_cnt,
                n_trades=trd_cnt,
                n_positions=int(nav_row.n_positions) if nav_row is not None else 0,
                strategy_version_id=str(existing_pl.strategy_version_id),
            )

        # 2. 检查全局 Kill-Switch 状态
        ks_row = (
            await session.execute(text("SELECT engaged, reason FROM ap.kill_switch_state WHERE scope = 'global'"))
        ).first()
        ks_engaged = bool(ks_row.engaged) if ks_row is not None else False
        ks_reason = str(ks_row.reason) if (ks_row is not None and ks_row.reason) else None

        pl_id = str(existing_pl.id) if existing_pl is not None else new_id("pl")
        now_utc = datetime.now(UTC)

        if existing_pl is None:
            await session.execute(
                text(
                    """
                    INSERT INTO ap.pipeline_runs (
                      id, account_id, trade_date, mode, strategy_version_id, snapshot_id,
                      status, steps, job_id, started_at
                    ) VALUES (
                      :id, :acc, :td, :mode, :sv, :snap,
                      CAST(:st AS ap.pipeline_status), '[]'::jsonb, :jid, :now
                    )
                    """
                ),
                {
                    "id": pl_id,
                    "acc": account_id,
                    "td": trade_date,
                    "mode": mode,
                    "sv": sv.id,
                    "snap": snapshot_id,
                    "st": "skipped_kill_switch" if ks_engaged else "running",
                    "jid": job_id,
                    "now": now_utc,
                },
            )
        else:
            await session.execute(
                text(
                    """
                    UPDATE ap.pipeline_runs
                       SET status = CAST(:st AS ap.pipeline_status),
                           strategy_version_id = :sv,
                           snapshot_id = coalesce(:snap, snapshot_id),
                           job_id = coalesce(:jid, job_id),
                           started_at = coalesce(started_at, :now),
                           error = NULL
                     WHERE id = :id
                    """
                ),
                {
                    "id": pl_id,
                    "st": "skipped_kill_switch" if ks_engaged else "running",
                    "sv": sv.id,
                    "snap": snapshot_id,
                    "jid": job_id,
                    "now": now_utc,
                },
            )

        if ks_engaged:
            await session.execute(
                text(
                    """
                    UPDATE ap.pipeline_runs
                       SET steps = CAST(:steps AS jsonb), finished_at = now()
                     WHERE id = :id
                    """
                ),
                {
                    "id": pl_id,
                    "steps": json.dumps(
                        [
                            {
                                "step": "kill_switch_check",
                                "status": "SKIP",
                                "elapsed_s": 0.0,
                                "detail": ks_reason or "已暂停",
                            }
                        ],
                        ensure_ascii=False,
                    ),
                },
            )
            return PaperDaySummary(
                pipeline_run_id=pl_id,
                account_id=account_id,
                trade_date=trade_date,
                exec_date=None,
                mode=mode,
                status="skipped_kill_switch",
                reused_idempotent=False,
                reconciled=True,
                kill_switch_engaged=True,
                equity=float(acc["cash"]),
                cash=float(acc["cash"]),
                nav=1.0,
                daily_ret=None,
                n_orders=0,
                n_trades=0,
                n_positions=0,
                strategy_version_id=sv.id,
            )

        # 3. 恢复交易日之前的确定性账户状态并执行 7 步每日流水线
        state_before, prev_equity = await self._load_state_before(
            session,
            account_id=account_id,
            trade_date=trade_date,
            initial_cash=float(acc["initial_cash"]),
            ks_engaged=False,
            ks_reason=None,
        )

        # 读取管理员通过 ops_action reduce_gross 设置的 target_gross（若存在）
        gross_row = (
            await session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'trading.target_gross'"))
        ).first()
        if gross_row is not None and isinstance(gross_row[0], (int, float)):
            # 若目标仓位缩减，通过等比缩放 max_weight 反映风险预算收敛
            g_ratio = max(0.2, min(1.0, float(gross_row[0])))
            sv = StrategyVersionSpec(
                id=sv.id,
                seq=sv.seq,
                factor_set=sv.factor_set,
                config=sv.config.with_(max_weight=min(sv.config.max_weight, g_ratio / max(1, sv.config.n_top) * 2.0)),
                config_hash=sv.config_hash,
                effective_from=sv.effective_from,
            )

        try:
            outcome: DailyOutcome = await asyncio.to_thread(
                run_daily,
                sv,
                mode=mode,
                trade_date=trade_date,
                panel=panel,
                state=state_before,
            )
        except PipelineError as exc:
            steps_json = [asdict(s) for s in exc.steps]
            await session.execute(
                text(
                    """
                    UPDATE ap.pipeline_runs
                       SET status = 'failed',
                           steps = CAST(:steps AS jsonb),
                           error = CAST(:err AS jsonb),
                           finished_at = now()
                     WHERE id = :id
                    """
                ),
                {
                    "id": pl_id,
                    "steps": json.dumps(steps_json, ensure_ascii=False),
                    "err": json.dumps({"type": type(exc).__name__, "message": str(exc)}, ensure_ascii=False),
                },
            )
            active_orders = int(
                (
                    await session.execute(
                        text(
                            """
                            SELECT count(*) FROM ap.orders
                             WHERE account_id = :acc AND status IN ('SUBMITTING', 'NOT_TRADED', 'PART_TRADED')
                            """
                        ),
                        {"acc": account_id},
                    )
                ).scalar_one()
            )
            if active_orders > 0:
                await engage_deterministic_kill_switch(
                    session,
                    reason=f"流水线失败且存在 {active_orders} 笔活跃挂单：{exc}",
                    trade_date=trade_date,
                    fingerprint=f"pipeline.failed:{account_id}:{trade_date.isoformat()}",
                    title="P1 流水线失败且存在挂单，自动暂停交易",
                    evidence={"pipeline_run_id": pl_id, "active_orders": active_orders, "error": str(exc)},
                )
            else:
                await _upsert_alert(
                    session,
                    fingerprint=f"pipeline.failed:{account_id}:{trade_date.isoformat()}",
                    severity="P1",
                    source="pipeline",
                    title="每日调仓流水线失败",
                    detail=str(exc),
                    evidence={"pipeline_run_id": pl_id, "trade_date": trade_date.isoformat()},
                    trade_date=trade_date,
                )
            raise

        # 4. 持久化 orders / trades / oms_events / positions_daily / nav_daily（全幂等键防重）
        exec_rep = outcome.execution_report
        pipe_res = outcome.pipeline_result
        exec_ts = outcome.exec_date or trade_date
        now_ts = datetime.now(UTC)

        n_orders = 0
        n_trades = 0
        total_fees = 0.0

        if exec_rep is not None and len(exec_rep.fills) > 0:
            for idx, r in exec_rep.fills.iterrows():
                raw_sym = str(r["symbol"])
                ex_sym = to_exchange_symbol(raw_sym)
                side = str(r["side"]).upper()
                direction = "LONG" if side == "BUY" else "SHORT"
                ordered_vol = float(r["ordered"])
                filled_vol = float(r["filled"])
                ref_price = float(r.get("limit_price") or r.get("ref_price") or 1.0)
                fill_price = float(r.get("fill_price") or ref_price)
                if not pd.notna(fill_price) or fill_price <= 0:
                    fill_price = ref_price
                fee = float(r.get("fee") or 0.0)
                total_fees += fee
                oms_st = _STATUS_MAP.get(
                    str(r.get("status") or ""), "ALL_TRADED" if filled_vol == ordered_vol else "CANCELLED"
                )
                coid = f"{account_id}:{trade_date.isoformat()}:{side}:{ex_sym}:{idx}"

                await session.execute(
                    text(
                        """
                        INSERT INTO ap.orders (
                          client_order_id, account_id, pipeline_run_id, trade_date, symbol,
                          direction, price, volume, traded, status, reason, created_at, updated_at
                        ) VALUES (
                          :coid, :acc, :pl, :td, :sym,
                          CAST(:dir AS ap.direction), :px, :vol, :trd, CAST(:st AS ap.oms_status),
                          :rsn, :now, :now
                        )
                        ON CONFLICT (client_order_id) DO NOTHING
                        """
                    ),
                    {
                        "coid": coid,
                        "acc": account_id,
                        "pl": pl_id,
                        "td": trade_date,
                        "sym": ex_sym,
                        "dir": direction,
                        "px": max(0.0001, ref_price),
                        "vol": max(1.0, ordered_vol),
                        "trd": min(max(0.0, filled_vol), max(1.0, ordered_vol)),
                        "st": oms_st,
                        "rsn": str(r.get("note") or ""),
                        "now": now_ts,
                    },
                )
                n_orders += 1

                if filled_vol > 0:
                    tid = f"tr:{coid}"
                    await session.execute(
                        text(
                            """
                            INSERT INTO ap.trades (
                              account_id, trade_id, client_order_id, trade_date, symbol,
                              direction, price, volume, fee, fee_breakdown, ts
                            ) VALUES (
                              :acc, :tid, :coid, :td, :sym,
                              CAST(:dir AS ap.direction), :px, :vol, :fee, CAST(:fb AS jsonb), :now
                            )
                            ON CONFLICT (account_id, trade_id) DO NOTHING
                            """
                        ),
                        {
                            "acc": account_id,
                            "tid": tid,
                            "coid": coid,
                            "td": trade_date,
                            "sym": ex_sym,
                            "dir": direction,
                            "px": max(0.0001, fill_price),
                            "vol": filled_vol,
                            "fee": round(fee, 2),
                            "fb": json.dumps({"total": round(fee, 2)}),
                            "now": now_ts,
                        },
                    )
                    n_trades += 1

        # 计算收盘估值与持仓快照
        source = PanelDataSource(panel)
        eval_ts = pd.Timestamp(exec_ts)
        if eval_ts not in panel.close_ffill.index:
            eval_ts = pd.Timestamp(trade_date)
        close_row = panel.close_ffill.loc[eval_ts]

        market_value = 0.0
        n_pos = 0
        for pos in outcome.next_state.positions:
            if pos.volume <= 0:
                continue
            code = pos.symbol.split(".", 1)[0]
            px_raw = close_row.get(code, pos.price)
            cpx = (
                float(px_raw)
                if isinstance(px_raw, (int, float)) and pd.notna(px_raw) and float(px_raw) > 0
                else float(pos.price)
            )
            mv = round(cpx * float(pos.volume), 2)
            market_value += mv
            n_pos += 1
            await session.execute(
                text(
                    """
                    INSERT INTO ap.positions_daily (
                      account_id, trade_date, symbol, volume, yd_volume, avg_price,
                      close_price, market_value, realized_pnl
                    ) VALUES (
                      :acc, :td, :sym, :vol, :ydv, :apx, :cpx, :mv, :rpnl
                    )
                    ON CONFLICT (account_id, trade_date, symbol) DO UPDATE
                      SET volume = EXCLUDED.volume,
                          yd_volume = EXCLUDED.yd_volume,
                          avg_price = EXCLUDED.avg_price,
                          close_price = EXCLUDED.close_price,
                          market_value = EXCLUDED.market_value,
                          realized_pnl = EXCLUDED.realized_pnl
                    """
                ),
                {
                    "acc": account_id,
                    "td": trade_date,
                    "sym": pos.symbol,
                    "vol": float(pos.volume),
                    "ydv": min(float(pos.yd_volume), float(pos.volume)),
                    "apx": round(max(0.0001, float(pos.price)), 4),
                    "cpx": round(max(0.0001, cpx), 4),
                    "mv": mv,
                    "rpnl": round(float(pos.realized_pnl), 2),
                },
            )

        cash_final = round(float(outcome.next_state.cash), 2)
        equity_final = round(cash_final + market_value, 2)
        init_cash_f = float(acc["initial_cash"])
        nav_val = equity_final / init_cash_f if init_cash_f > 0 else 1.0
        daily_ret = ((equity_final / prev_equity) - 1.0) if (prev_equity is not None and prev_equity > 0) else 0.0

        # 基准净值（hs300）
        bench_close: float | None = None
        bench_nav: float | None = None
        if panel.bench is not None and not panel.bench.empty and eval_ts in panel.bench.index:
            bcol = "hs300" if "hs300" in panel.bench.columns else str(panel.bench.columns[0])
            b_val = panel.bench.at[eval_ts, bcol]
            if isinstance(b_val, (int, float)) and pd.notna(b_val) and float(b_val) > 0:
                bench_close = float(b_val)
                first_b = (
                    await session.execute(
                        text(
                            """
                            SELECT bench_close FROM ap.nav_daily
                             WHERE account_id = :acc AND bench_close IS NOT NULL
                             ORDER BY trade_date ASC LIMIT 1
                            """
                        ),
                        {"acc": account_id},
                    )
                ).first()
                base_b = float(first_b.bench_close) if first_b is not None else bench_close
                bench_nav = bench_close / base_b if base_b > 0 else 1.0

        reconciled = bool(exec_rep.reconciled) if exec_rep is not None else True
        recon_diffs: list[dict[str, Any]] = []
        if exec_rep is not None and not reconciled:
            recon_diffs = list(exec_rep.position_diffs)
            if abs(exec_rep.cash_diff) >= 0.01:
                recon_diffs.append({"kind": "cash_diff", "diff": round(exec_rep.cash_diff, 4)})

        turnover_val = float(pipe_res.info.get("turnover", 0.0)) if pipe_res is not None else 0.0

        await session.execute(
            text(
                """
                INSERT INTO ap.nav_daily (
                  account_id, trade_date, cash, market_value, equity, nav,
                  bench_close, bench_nav, daily_ret, fees, turnover,
                  n_positions, reconciled, recon_diffs
                ) VALUES (
                  :acc, :td, :cash, :mv, :eq, :nav,
                  :bc, :bn, :dret, :fees, :to,
                  :npos, :rec, CAST(:rd AS jsonb)
                )
                ON CONFLICT (account_id, trade_date) DO UPDATE
                  SET cash = EXCLUDED.cash,
                      market_value = EXCLUDED.market_value,
                      equity = EXCLUDED.equity,
                      nav = EXCLUDED.nav,
                      bench_close = EXCLUDED.bench_close,
                      bench_nav = EXCLUDED.bench_nav,
                      daily_ret = EXCLUDED.daily_ret,
                      fees = EXCLUDED.fees,
                      turnover = EXCLUDED.turnover,
                      n_positions = EXCLUDED.n_positions,
                      reconciled = EXCLUDED.reconciled,
                      recon_diffs = EXCLUDED.recon_diffs
                """
            ),
            {
                "acc": account_id,
                "td": trade_date,
                "cash": cash_final,
                "mv": round(market_value, 2),
                "eq": equity_final,
                "nav": nav_val,
                "bc": bench_close,
                "bn": bench_nav,
                "dret": daily_ret,
                "fees": round(total_fees, 2),
                "to": turnover_val,
                "npos": n_pos,
                "rec": reconciled,
                "rd": json.dumps(recon_diffs, ensure_ascii=False),
            },
        )

        # 5. 确定性 P1 Kill-Switch 检查（对账不一致 或 单日亏损超限）
        ks_triggered = False
        if not reconciled:
            ks_triggered = True
            await engage_deterministic_kill_switch(
                session,
                reason=f"模拟盘对账不一致（{trade_date}）：diffs={len(recon_diffs)}",
                trade_date=trade_date,
                fingerprint=f"exec.reconcile:{account_id}:{trade_date.isoformat()}",
                title="P1 模拟盘对账不一致，自动暂停交易",
                evidence={"account_id": account_id, "diffs": recon_diffs, "pipeline_run_id": pl_id},
            )
        elif daily_ret <= -self.max_daily_loss_pct:
            ks_triggered = True
            await engage_deterministic_kill_switch(
                session,
                reason=f"单日亏损 {daily_ret:.2%} 超过熔断阈值 -{self.max_daily_loss_pct:.2%}",
                trade_date=trade_date,
                fingerprint=f"risk.daily_loss:{account_id}:{trade_date.isoformat()}",
                title="P1 单日亏损超限，自动暂停交易",
                evidence={"account_id": account_id, "daily_ret": daily_ret, "threshold": -self.max_daily_loss_pct},
            )

        # 写入 OMS settle 事件与更新账户头寸/现金
        await session.execute(
            text(
                """
                INSERT INTO ap.oms_events (account_id, pipeline_run_id, type, payload)
                VALUES (:acc, :pl, 'settle', CAST(:pld AS jsonb))
                """
            ),
            {
                "acc": account_id,
                "pl": pl_id,
                "pld": json.dumps(
                    {
                        "trade_date": trade_date.isoformat(),
                        "exec_date": exec_ts.isoformat(),
                        "cash": cash_final,
                        "equity": equity_final,
                        "reconciled": reconciled,
                        "n_positions": n_pos,
                    },
                    ensure_ascii=False,
                ),
            },
        )
        await session.execute(
            text(
                """
                UPDATE ap.paper_accounts
                   SET cash = :cash,
                       last_trade_date = greatest(coalesce(last_trade_date, :td), :td),
                       status = CASE WHEN :ks THEN 'paused' ELSE status END,
                       version = version + 1,
                       updated_at = now()
                 WHERE id = :acc
                """
            ),
            {"cash": cash_final, "td": trade_date, "ks": ks_triggered, "acc": account_id},
        )

        final_pl_status = "failed" if not reconciled else "succeeded"
        await session.execute(
            text(
                """
                UPDATE ap.pipeline_runs
                   SET status = CAST(:st AS ap.pipeline_status),
                       steps = CAST(:steps AS jsonb),
                       manifest = CAST(:man AS jsonb),
                       finished_at = now()
                 WHERE id = :id
                """
            ),
            {
                "id": pl_id,
                "st": final_pl_status,
                "steps": json.dumps([asdict(s) for s in outcome.steps], ensure_ascii=False),
                "man": json.dumps(
                    {
                        "strategy_version_id": sv.id,
                        "config_hash": sv.config_hash,
                        "snapshot_id": snapshot_id,
                        "exec_date": exec_ts.isoformat(),
                        "calendar_len": len(source.calendar),
                    },
                    ensure_ascii=False,
                ),
            },
        )
        await pg_notify_async(
            session,
            "notifications",
            json.dumps({"t": "pipeline.finished", "id": pl_id, "status": final_pl_status}),
        )

        return PaperDaySummary(
            pipeline_run_id=pl_id,
            account_id=account_id,
            trade_date=trade_date,
            exec_date=exec_ts,
            mode=mode,
            status=final_pl_status,
            reused_idempotent=False,
            reconciled=reconciled,
            kill_switch_engaged=ks_triggered,
            equity=equity_final,
            cash=cash_final,
            nav=nav_val,
            daily_ret=daily_ret,
            n_orders=n_orders,
            n_trades=n_trades,
            n_positions=n_pos,
            strategy_version_id=sv.id,
        )

    async def replay_range(
        self,
        session: AsyncSession,
        *,
        account_id: str,
        start_date: date,
        end_date: date,
        panel: FactorPanel,
        snapshot_id: str,
        actor: Principal,
        allow_sealed_window: bool = False,
        split_id: str | None = None,
        strategy_version_id: str | None = None,
        initial_cash: float = 1_000_000.0,
        rebalance_only: bool = True,
    ) -> list[PaperDaySummary]:
        """按日期区间回放模拟盘（带封存窗口信任边界校验与逐日持久化对账）。"""
        acc = await self.ensure_account(
            session,
            account_id=account_id,
            mode="replay",
            strategy_version_id=strategy_version_id,
            initial_cash=initial_cash,
        )
        sv_id = strategy_version_id or str(acc["strategy_version_id"])

        await self.check_and_audit_replay_window(
            session,
            start_date=start_date,
            end_date=end_date,
            snapshot_id=snapshot_id,
            is_synthetic=panel.is_synthetic,
            strategy_version_id=sv_id,
            actor=actor,
            allow_sealed_window=allow_sealed_window,
            split_id=split_id,
        )

        source = PanelDataSource(panel)
        if rebalance_only:
            all_dates = source.rebalance_dates(start=start_date.isoformat(), end=end_date.isoformat())
        else:
            cal = source.calendar
            all_dates = cal[(cal >= pd.Timestamp(start_date)) & (cal <= pd.Timestamp(end_date))]

        # 排除面板最后一个交易日（次日开盘执行需要 next_trading_day）
        last_cal = source.calendar[-1]
        dates = [ts.date() for ts in all_dates if ts < last_cal]

        summaries: list[PaperDaySummary] = []
        for td in dates:
            summary = await self.run_day(
                session,
                account_id=account_id,
                trade_date=td,
                mode="replay",
                panel=panel,
                snapshot_id=snapshot_id,
                strategy_version_id=sv_id,
                initial_cash=initial_cash,
            )
            summaries.append(summary)
            if summary.kill_switch_engaged:
                break
        return summaries

    async def replay_ab_experiment(
        self,
        session: AsyncSession,
        *,
        experiment_id: str,
        start_date: date,
        end_date: date,
        panel: FactorPanel,
        snapshot_id: str,
        actor: Principal,
        allow_sealed_window: bool = False,
        split_id: str | None = None,
        rebalance_only: bool = True,
    ) -> dict[str, Any]:
        """在完全相同的行情快照与交易日区间上并行回放 A/B 实验的 Champion 与 Challenger 账户。"""
        row = (
            await session.execute(
                text(
                    """
                    SELECT id, name, champion_account_id, challenger_account_id,
                           champion_sv_id, challenger_sv_id
                      FROM ap.paper_ab_experiments
                     WHERE id = :eid
                    """
                ),
                {"eid": experiment_id},
            )
        ).first()
        if row is None:
            raise NotFoundError(f"未找到 A/B 对照实验：{experiment_id}")

        champ_days = await self.replay_range(
            session,
            account_id=str(row.champion_account_id),
            start_date=start_date,
            end_date=end_date,
            panel=panel,
            snapshot_id=snapshot_id,
            actor=actor,
            allow_sealed_window=allow_sealed_window,
            split_id=split_id,
            strategy_version_id=str(row.champion_sv_id),
            rebalance_only=rebalance_only,
        )
        chall_days = await self.replay_range(
            session,
            account_id=str(row.challenger_account_id),
            start_date=start_date,
            end_date=end_date,
            panel=panel,
            snapshot_id=snapshot_id,
            actor=actor,
            allow_sealed_window=allow_sealed_window,
            split_id=split_id,
            strategy_version_id=str(row.challenger_sv_id),
            rebalance_only=rebalance_only,
        )
        return {
            "experiment_id": str(row.id),
            "name": str(row.name),
            "champion_account_id": str(row.champion_account_id),
            "challenger_account_id": str(row.challenger_account_id),
            "champion_days": len(champ_days),
            "challenger_days": len(chall_days),
            "champion_final_nav": champ_days[-1].nav if champ_days else 1.0,
            "challenger_final_nav": chall_days[-1].nav if chall_days else 1.0,
            "all_reconciled": all(r.reconciled for r in [*champ_days, *chall_days]),
        }
