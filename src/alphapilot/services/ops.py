"""运维、模拟盘只读查询、告警、日报、快照与模型路由视图服务（frontend.md §6.1 & §6.7–§6.9）。"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.core.ids import new_id
from alphapilot.core.settings import Settings
from alphapilot.db.audit import append_audit_async
from alphapilot.db.engine import pg_notify_async
from alphapilot.services.auth import Principal
from alphapilot.services.errors import ConflictError, NotFoundError, ValidationServiceError


class OpsQueryService:
    """面向 Web 控制台的快照、路由、流水线、模拟盘、Kill-switch、告警与日报服务。"""

    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    async def list_snapshots_and_splits(self, session: AsyncSession) -> dict[str, Any]:
        snaps = (
            await session.execute(
                text(
                    """
                    SELECT id, universe_id, n_symbols, date_min, date_max, as_of,
                           is_synthetic, known_biases, created_at
                      FROM ap.data_snapshots
                     ORDER BY as_of DESC, created_at DESC
                     LIMIT 50
                    """
                )
            )
        ).all()
        splits = (
            await session.execute(
                text(
                    """
                    SELECT id, is_start, is_end, embargo_days, holdout_start, holdout_end,
                           data_end, holdout_window_id, description, created_at
                      FROM ap.splits
                     ORDER BY created_at DESC
                     LIMIT 20
                    """
                )
            )
        ).all()
        return {
            "snapshots": [
                {
                    "id": str(r.id),
                    "universe_id": str(r.universe_id),
                    "n_symbols": int(r.n_symbols),
                    "date_min": r.date_min.isoformat(),
                    "date_max": r.date_max.isoformat(),
                    "as_of": r.as_of.isoformat(),
                    "is_synthetic": bool(r.is_synthetic),
                    "known_biases": list(r.known_biases or []),
                    "created_at": r.created_at.isoformat(),
                }
                for r in snaps
            ],
            "splits": [
                {
                    "id": str(r.id),
                    "is_start": r.is_start.isoformat(),
                    "is_end": r.is_end.isoformat(),
                    "embargo_days": int(r.embargo_days),
                    "holdout_start": r.holdout_start.isoformat(),
                    "holdout_end": r.holdout_end.isoformat(),
                    "data_end": r.data_end.isoformat(),
                    "holdout_window_id": str(r.holdout_window_id),
                    "description": str(r.description or ""),
                }
                for r in splits
            ],
        }

    def get_llm_routing(self) -> dict[str, Any]:
        """从 configs/llm.yaml 的原始配置段返回只读路由表与可用模型白名单。"""
        raw = self._settings.llm if isinstance(self._settings.llm, dict) else {}
        raw_p = raw.get("providers")
        providers_raw: dict[str, Any] = raw_p if isinstance(raw_p, dict) else {}
        raw_r = raw.get("roles")
        roles_raw: dict[str, Any] = raw_r if isinstance(raw_r, dict) else {}
        models: list[dict[str, Any]] = [
            {
                "ref": "fake:scripted",
                "provider": "fake",
                "model": "scripted",
                "knowledge_cutoff": "2026-08-13",
            }
        ]
        for pname, pcfg in providers_raw.items():
            if not isinstance(pcfg, dict):
                continue
            m_map = pcfg.get("models")
            if isinstance(m_map, dict):
                for mname, mcfg in m_map.items():
                    cutoff = mcfg.get("knowledge_cutoff") if isinstance(mcfg, dict) else None
                    models.append(
                        {
                            "ref": f"{pname}:{mname}",
                            "provider": str(pname),
                            "model": str(mname),
                            "knowledge_cutoff": str(cutoff) if cutoff else None,
                        }
                    )
        roles: list[dict[str, Any]] = []
        for rname, rcfg in roles_raw.items():
            if not isinstance(rcfg, dict):
                continue
            roles.append(
                {
                    "role": str(rname),
                    "primary": str(rcfg.get("primary") or ""),
                    "fallback": list(rcfg.get("fallback") or []),
                    "mode": str(rcfg.get("mode") or "text"),
                    "thinking": bool(rcfg.get("thinking", False)),
                }
            )
        return {"models": models, "roles": roles}

    async def get_notification_snapshot(self, session: AsyncSession) -> dict[str, Any]:
        apv_rows = (
            await session.execute(
                text(
                    """
                    SELECT kind::text AS kind, count(*) AS cnt
                      FROM ap.approvals
                     WHERE status = 'pending'
                     GROUP BY kind
                    """
                )
            )
        ).all()
        by_kind = {str(r.kind): int(r.cnt) for r in apv_rows}
        open_alerts = int(
            (await session.execute(text("SELECT count(*) FROM ap.alerts WHERE status = 'open'"))).scalar_one()
        )
        ks = await self.get_kill_switch(session)
        return {
            "pending_approvals": sum(by_kind.values()),
            "pending_by_kind": by_kind,
            "open_alerts": open_alerts,
            "kill_switch_engaged": bool(ks["engaged"]),
        }

    async def get_kill_switch(self, session: AsyncSession, *, scope: str = "global") -> dict[str, Any]:
        row = (
            await session.execute(text("SELECT * FROM ap.kill_switch_state WHERE scope = :sc"), {"sc": scope})
        ).first()
        if row is None:
            return {
                "scope": scope,
                "engaged": False,
                "reason": None,
                "engaged_at": None,
                "engaged_by": None,
                "release_approval_id": None,
                "version": 0,
            }
        return {
            "scope": str(row.scope),
            "engaged": bool(row.engaged),
            "reason": str(row.reason) if row.reason else None,
            "engaged_at": row.engaged_at.isoformat() if row.engaged_at else None,
            "engaged_by": str(row.engaged_by) if row.engaged_by else None,
            "release_approval_id": str(row.release_approval_id) if row.release_approval_id else None,
            "version": int(row.version),
        }

    async def engage_kill_switch(
        self,
        session: AsyncSession,
        *,
        scope: str,
        reason: str,
        principal: Principal,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        clean = reason.strip()
        if len(clean) < 5:
            raise ValidationServiceError("暂停交易理由至少需要 5 个字符")
        await session.execute(
            text("SELECT ap.engage_kill_switch(:sc, :reason, :actor)"),
            {"sc": scope, "reason": clean, "actor": principal.user_id},
        )
        await append_audit_async(
            session,
            actor=principal.user_id,
            action="kill_switch.engage",
            subject=f"kill_switch:{scope}",
            after={"engaged": True, "reason": clean},
            request_id=request_id,
        )
        return await self.get_kill_switch(session, scope=scope)

    async def request_release_kill_switch(
        self,
        session: AsyncSession,
        *,
        scope: str,
        reason: str,
        principal: Principal,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        ks = await self.get_kill_switch(session, scope=scope)
        if not ks["engaged"]:
            raise ConflictError("当前未处于交易暂停状态，无需申请解除")
        clean = reason.strip()
        if len(clean) < 10:
            raise ValidationServiceError("申请解除交易暂停理由至少需要 10 个字符")
        ttl_row = (
            await session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'approval.ttl_hours'"))
        ).first()
        ttl_hours = int(ttl_row[0]) if (ttl_row is not None and isinstance(ttl_row[0], (int, float))) else 168
        now = datetime.now(UTC)
        apv_id = new_id("apv")
        fp = f"{now.date().isoformat()}:release_kill_switch:{scope}"
        payload = {"scope": scope, "reason": clean, "engaged_reason": ks["reason"]}
        try:
            await session.execute(
                text(
                    """
                    INSERT INTO ap.approvals (
                      id, kind, status, subject_type, subject_id,
                      action, fingerprint, payload, requested_by, requested_at, expires_at
                    ) VALUES (
                      :id, 'ops_action', 'pending', 'ops', :sid,
                      'release_kill_switch', :fp, CAST(:payload AS jsonb), :req, :now, :exp
                    )
                    """
                ),
                {
                    "id": apv_id,
                    "sid": f"kill_switch:{scope}",
                    "fp": fp,
                    "payload": json.dumps(payload, ensure_ascii=False),
                    "req": principal.user_id,
                    "now": now,
                    "exp": now + timedelta(hours=ttl_hours),
                },
            )
        except IntegrityError as exc:
            raise ConflictError("已存在待处理的解除 kill-switch 审批单") from exc

        await session.execute(
            text("UPDATE ap.kill_switch_state SET release_approval_id = :aid WHERE scope = :sc"),
            {"aid": apv_id, "sc": scope},
        )
        await append_audit_async(
            session,
            actor=principal.user_id,
            action="kill_switch.release_request",
            subject=f"kill_switch:{scope}",
            after={"approval_id": apv_id, "reason": clean},
            request_id=request_id,
        )
        await pg_notify_async(
            session, "notifications", json.dumps({"t": "approval.pending", "id": apv_id, "kind": "ops_action"})
        )
        return {"approval_id": apv_id, "status": "pending", "scope": scope}

    async def list_pipeline_runs(
        self,
        session: AsyncSession,
        *,
        trade_date: date | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, account_id, trade_date, mode, strategy_version_id, snapshot_id,
                           status::text AS status, steps, error, started_at, finished_at, created_at
                      FROM ap.pipeline_runs
                     WHERE (CAST(:td AS date) IS NULL OR trade_date = :td)
                     ORDER BY trade_date DESC, created_at DESC
                     LIMIT :lim
                    """
                ),
                {"td": trade_date, "lim": max(1, min(limit, 100))},
            )
        ).all()
        return {
            "items": [
                {
                    "id": str(r.id),
                    "account_id": str(r.account_id),
                    "trade_date": r.trade_date.isoformat(),
                    "mode": str(r.mode),
                    "strategy_version_id": str(r.strategy_version_id),
                    "snapshot_id": str(r.snapshot_id) if r.snapshot_id else None,
                    "status": str(r.status),
                    "steps": list(r.steps or []),
                    "error": dict(r.error) if isinstance(r.error, dict) else None,
                    "started_at": r.started_at.isoformat() if r.started_at else None,
                    "finished_at": r.finished_at.isoformat() if r.finished_at else None,
                }
                for r in rows
            ]
        }

    async def list_paper_accounts(self, session: AsyncSession) -> dict[str, Any]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT a.id, a.name, a.mode, a.strategy_version_id, a.initial_cash, a.cash,
                           a.last_trade_date, a.pin_strategy_version, a.status, a.created_at,
                           sv.seq AS strategy_version_seq, sv.name AS strategy_version_name
                      FROM ap.paper_accounts a
                      LEFT JOIN ap.strategy_versions sv ON sv.id = a.strategy_version_id
                     ORDER BY CASE WHEN a.id = 'paper-main' THEN 0 ELSE 1 END, a.id ASC
                    """
                )
            )
        ).all()
        return {
            "items": [
                {
                    "id": str(r.id),
                    "name": str(r.name),
                    "mode": str(r.mode),
                    "strategy_version_id": str(r.strategy_version_id),
                    "strategy_version_seq": int(r.strategy_version_seq) if r.strategy_version_seq is not None else None,
                    "strategy_version_name": str(r.strategy_version_name) if r.strategy_version_name else None,
                    "pin_strategy_version": bool(r.pin_strategy_version),
                    "initial_cash": float(r.initial_cash),
                    "cash": float(r.cash),
                    "last_trade_date": r.last_trade_date.isoformat() if r.last_trade_date else None,
                    "status": str(r.status),
                }
                for r in rows
            ]
        }

    async def get_paper_nav(
        self,
        session: AsyncSession,
        *,
        account_id: str,
        since: date | None = None,
    ) -> dict[str, Any]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT trade_date, cash, market_value, equity, nav, bench_nav,
                           daily_ret, fees, turnover, n_positions, reconciled, recon_diffs
                      FROM ap.nav_daily
                     WHERE account_id = :aid
                       AND (CAST(:since AS date) IS NULL OR trade_date >= :since)
                     ORDER BY trade_date ASC
                    """
                ),
                {"aid": account_id, "since": since},
            )
        ).all()
        return {
            "account_id": account_id,
            "items": [
                {
                    "trade_date": r.trade_date.isoformat(),
                    "cash": float(r.cash),
                    "market_value": float(r.market_value),
                    "equity": float(r.equity),
                    "nav": float(r.nav),
                    "bench_nav": float(r.bench_nav) if r.bench_nav is not None else None,
                    "daily_ret": float(r.daily_ret) if r.daily_ret is not None else None,
                    "fees": float(r.fees),
                    "turnover": float(r.turnover) if r.turnover is not None else None,
                    "n_positions": int(r.n_positions),
                    "reconciled": bool(r.reconciled),
                    "recon_diffs": list(r.recon_diffs or []),
                }
                for r in rows
            ],
        }

    async def get_paper_positions(
        self,
        session: AsyncSession,
        *,
        account_id: str,
        trade_date: date | None = None,
    ) -> dict[str, Any]:
        eff_date = trade_date
        if eff_date is None:
            latest = (
                await session.execute(
                    text("SELECT max(trade_date) FROM ap.positions_daily WHERE account_id = :aid"),
                    {"aid": account_id},
                )
            ).scalar_one()
            eff_date = latest
        if eff_date is None:
            return {"account_id": account_id, "trade_date": None, "items": []}
        rows = (
            await session.execute(
                text(
                    """
                    SELECT symbol, volume, yd_volume, avg_price, close_price, market_value, realized_pnl
                      FROM ap.positions_daily
                     WHERE account_id = :aid AND trade_date = :td
                     ORDER BY market_value DESC NULLS LAST, symbol ASC
                    """
                ),
                {"aid": account_id, "td": eff_date},
            )
        ).all()
        return {
            "account_id": account_id,
            "trade_date": eff_date.isoformat(),
            "items": [
                {
                    "symbol": str(r.symbol),
                    "volume": float(r.volume),
                    "yd_volume": float(r.yd_volume),
                    "avg_price": float(r.avg_price),
                    "close_price": float(r.close_price) if r.close_price is not None else None,
                    "market_value": float(r.market_value) if r.market_value is not None else None,
                    "realized_pnl": float(r.realized_pnl),
                }
                for r in rows
            ],
        }

    async def get_paper_orders(
        self,
        session: AsyncSession,
        *,
        account_id: str,
        trade_date: date | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, client_order_id, trade_date, symbol, direction::text AS direction,
                           price, volume, traded, status::text AS status, reason, outcome, created_at
                      FROM ap.orders
                     WHERE account_id = :aid
                       AND (CAST(:td AS date) IS NULL OR trade_date = :td)
                     ORDER BY id DESC
                     LIMIT :lim
                    """
                ),
                {"aid": account_id, "td": trade_date, "lim": max(1, min(limit, 200))},
            )
        ).all()
        return {
            "account_id": account_id,
            "items": [
                {
                    "id": int(r.id),
                    "client_order_id": str(r.client_order_id),
                    "trade_date": r.trade_date.isoformat(),
                    "symbol": str(r.symbol),
                    "direction": str(r.direction),
                    "price": float(r.price),
                    "volume": float(r.volume),
                    "traded": float(r.traded),
                    "status": str(r.status),
                    "reason": str(r.reason or ""),
                    "outcome": str(r.outcome) if r.outcome else None,
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ],
        }

    async def get_paper_trades(
        self,
        session: AsyncSession,
        *,
        account_id: str,
        trade_date: date | None = None,
        limit: int = 100,
    ) -> dict[str, Any]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, trade_id, client_order_id, trade_date, symbol, direction::text AS direction,
                           price, volume, fee, fee_breakdown, ts
                      FROM ap.trades
                     WHERE account_id = :aid
                       AND (CAST(:td AS date) IS NULL OR trade_date = :td)
                     ORDER BY id DESC
                     LIMIT :lim
                    """
                ),
                {"aid": account_id, "td": trade_date, "lim": max(1, min(limit, 200))},
            )
        ).all()
        return {
            "account_id": account_id,
            "items": [
                {
                    "id": int(r.id),
                    "trade_id": str(r.trade_id),
                    "client_order_id": str(r.client_order_id),
                    "trade_date": r.trade_date.isoformat(),
                    "symbol": str(r.symbol),
                    "direction": str(r.direction),
                    "price": float(r.price),
                    "volume": float(r.volume),
                    "fee": float(r.fee),
                    "fee_breakdown": dict(r.fee_breakdown) if isinstance(r.fee_breakdown, dict) else {},
                    "ts": r.ts.isoformat(),
                }
                for r in rows
            ],
        }

    async def get_paper_reconciliation(self, session: AsyncSession, *, account_id: str) -> dict[str, Any]:
        row = (
            await session.execute(
                text(
                    """
                    SELECT trade_date, reconciled, recon_diffs
                      FROM ap.nav_daily
                     WHERE account_id = :aid
                     ORDER BY trade_date DESC
                     LIMIT 1
                    """
                ),
                {"aid": account_id},
            )
        ).first()
        if row is None:
            return {"account_id": account_id, "status": "none", "trade_date": None, "diffs": []}
        return {
            "account_id": account_id,
            "status": "ok" if bool(row.reconciled) else "mismatch",
            "trade_date": row.trade_date.isoformat(),
            "diffs": list(row.recon_diffs or []),
        }

    async def list_alerts(
        self,
        session: AsyncSession,
        *,
        status: str | None = None,
        severity: str | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, fingerprint, severity::text AS severity, status::text AS status,
                           source, title, detail, evidence, trade_date,
                           first_seen, last_seen, count AS hit_count, acked_by, acked_at
                      FROM ap.alerts
                     WHERE (CAST(:st AS text) IS NULL OR status = CAST(:st AS ap.alert_status))
                       AND (CAST(:sev AS text) IS NULL OR severity = CAST(:sev AS ap.alert_severity))
                     ORDER BY last_seen DESC, id DESC
                     LIMIT :lim
                    """
                ),
                {"st": status, "sev": severity, "lim": max(1, min(limit, 200))},
            )
        ).all()
        return {
            "items": [
                {
                    "id": int(r.id),
                    "fingerprint": str(r.fingerprint),
                    "severity": str(r.severity),
                    "status": str(r.status),
                    "source": str(r.source),
                    "title": str(r.title),
                    "detail": str(r.detail or ""),
                    "evidence": dict(r.evidence) if isinstance(r.evidence, dict) else {},
                    "trade_date": r.trade_date.isoformat() if r.trade_date else None,
                    "first_seen": r.first_seen.isoformat(),
                    "last_seen": r.last_seen.isoformat(),
                    "count": int(r.hit_count),
                    "acked_by": str(r.acked_by) if r.acked_by else None,
                    "acked_at": r.acked_at.isoformat() if r.acked_at else None,
                }
                for r in rows
            ]
        }

    async def ack_alert(
        self,
        session: AsyncSession,
        *,
        alert_id: int,
        principal: Principal,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        row = (
            await session.execute(
                text(
                    """
                    UPDATE ap.alerts
                       SET status = 'acked', acked_by = :actor, acked_at = now()
                     WHERE id = :id AND status = 'open'
                    RETURNING id, status::text AS status, acked_by, acked_at
                    """
                ),
                {"actor": principal.user_id, "id": alert_id},
            )
        ).first()
        if row is None:
            raise NotFoundError(f"未找到可确认的 open 告警：{alert_id}")
        await append_audit_async(
            session,
            actor=principal.user_id,
            action="alert.ack",
            subject=f"alert:{alert_id}",
            after={"status": "acked"},
            request_id=request_id,
        )
        return {
            "id": int(row.id),
            "status": str(row.status),
            "acked_by": str(row.acked_by),
            "acked_at": row.acked_at.isoformat(),
        }

    async def list_daily_reports(self, session: AsyncSession, *, limit: int = 30) -> dict[str, Any]:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT trade_date, pipeline_run_id, faithfulness_passed, created_at
                      FROM ap.daily_reports
                     ORDER BY trade_date DESC
                     LIMIT :lim
                    """
                ),
                {"lim": max(1, min(limit, 100))},
            )
        ).all()
        return {
            "items": [
                {
                    "trade_date": r.trade_date.isoformat(),
                    "pipeline_run_id": str(r.pipeline_run_id) if r.pipeline_run_id else None,
                    "faithfulness_passed": bool(r.faithfulness_passed),
                    "created_at": r.created_at.isoformat(),
                }
                for r in rows
            ]
        }

    async def get_daily_report(self, session: AsyncSession, *, trade_date: date) -> dict[str, Any]:
        row = (
            await session.execute(
                text("SELECT * FROM ap.daily_reports WHERE trade_date = :td"),
                {"td": trade_date},
            )
        ).first()
        if row is None:
            raise NotFoundError(f"未找到交易日 {trade_date.isoformat()} 的监控日报")
        return {
            "trade_date": row.trade_date.isoformat(),
            "pipeline_run_id": str(row.pipeline_run_id) if row.pipeline_run_id else None,
            "thread_id": str(row.thread_id),
            "markdown": str(row.markdown),
            "facts": dict(row.facts) if isinstance(row.facts, dict) else {},
            "refs": list(row.refs or []),
            "faithfulness_passed": bool(row.faithfulness_passed),
            "faithfulness_issues": list(row.faithfulness_issues or []),
            "created_at": row.created_at.isoformat(),
            "updated_at": row.updated_at.isoformat(),
        }
