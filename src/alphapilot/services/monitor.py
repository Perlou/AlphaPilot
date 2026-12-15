"""每日监控服务：对接 PostgreSQL 采集确定性证据、驱动 Monitor Graph 并持久化日报（agents.md §8）。

注意：本模块引入 agents.monitor 与 pipeline.health，仅供 worker 与 cli 调用，绝不由 alphapilot.api 导入（R9）。
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, time, timedelta
from typing import Any

import pandas as pd
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.agents.monitor.graph import run_monitor_graph
from alphapilot.agents.monitor.state import Evidence, MonitorCollection, MonitorDeps
from alphapilot.core.ids import new_id
from alphapilot.db.audit import append_audit_async
from alphapilot.db.engine import pg_notify_async
from alphapilot.db.models import AltChunkRow
from alphapilot.llm.router import LLMRouter
from alphapilot.pipeline.health import build_alerts, nav_metrics
from alphapilot.quant.alt.chunker import TextChunk, sanitize_alt_text
from alphapilot.quant.alt.pit import SHANGHAI_TZ
from alphapilot.quant.alt.retriever import PitBm25Retriever
from alphapilot.services.paper import _upsert_alert
from alphapilot.services.strategy_versions import (
    ensure_initial_strategy_version,
    get_active_strategy_version,
)


class PgMonitorDataPort:
    """基于 Postgres AsyncSession 的 MonitorDataPort 实现。"""

    def __init__(self, session: AsyncSession, *, requested_by: str = "system:monitor") -> None:
        self._session = session
        self._requested_by = requested_by

    async def collect(  # noqa: PLR0912, PLR0915
        self,
        *,
        as_of: str,
        account: str,
        strategy_version_id: str,
    ) -> MonitorCollection:
        _ = strategy_version_id
        td = date.fromisoformat(as_of)
        evidence: list[Evidence] = []
        alert_keys: list[str] = []

        # 1. NAV 历史与收益/回撤指标
        nav_rows = (
            await self._session.execute(
                text(
                    """
                    SELECT trade_date, cash, market_value, equity, nav, bench_nav,
                           daily_ret, fees, turnover, n_positions, reconciled, recon_diffs
                      FROM ap.nav_daily
                     WHERE account_id = :acc AND trade_date <= :td
                     ORDER BY trade_date ASC
                    """
                ),
                {"acc": account, "td": td},
            )
        ).all()

        nav_m: dict[str, float] | None = None
        last_reconciled = True
        last_n_diffs = 0
        if nav_rows:
            last = nav_rows[-1]
            last_reconciled = bool(last.reconciled)
            diffs = list(last.recon_diffs) if isinstance(last.recon_diffs, list) else []
            last_n_diffs = len(diffs)

            nav_vals: dict[str, float | str | bool | None] = {
                "nav": float(last.nav),
                "equity": float(last.equity),
                "cash": float(last.cash),
                "daily_ret": float(last.daily_ret) if last.daily_ret is not None else 0.0,
                "n_positions": float(last.n_positions),
            }
            if len(nav_rows) >= 2:
                idx = pd.DatetimeIndex([pd.Timestamp(r.trade_date) for r in nav_rows])
                nav_s = pd.Series([float(r.nav) for r in nav_rows], index=idx)
                bench_s = pd.Series(
                    [float(r.bench_nav) if r.bench_nav is not None else 1.0 for r in nav_rows],
                    index=idx,
                )
                nav_m = nav_metrics(nav_s, bench_s)
                for k, v in nav_m.items():
                    if pd.notna(v):
                        nav_vals[k] = float(v)
            else:
                nav_vals["cum_return"] = float(last.nav) - 1.0
                nav_vals["current_drawdown"] = min(0.0, float(last.nav) - 1.0)
                nav_vals["max_drawdown"] = min(0.0, float(last.nav) - 1.0)

            evidence.append(
                Evidence(
                    evidence_id=f"ev:nav:{as_of}",
                    kind="nav",
                    subject=account,
                    as_of=as_of,
                    values=nav_vals,
                    source=f"ap.nav_daily:{account}:{last.trade_date}",
                )
            )
            evidence.append(
                Evidence(
                    evidence_id=f"ev:reconcile:{as_of}",
                    kind="reconcile",
                    subject=account,
                    as_of=as_of,
                    values={"reconciled": last_reconciled, "n_diffs": float(last_n_diffs)},
                    source=f"ap.nav_daily:{account}:{last.trade_date}",
                )
            )

        # 2. 当日持仓摘要
        pos_rows = (
            await self._session.execute(
                text(
                    """
                    SELECT symbol, volume, yd_volume, market_value
                      FROM ap.positions_daily
                     WHERE account_id = :acc AND trade_date = :td AND volume > 0
                    """
                ),
                {"acc": account, "td": td},
            )
        ).all()
        if pos_rows:
            total_mv = sum(float(r.market_value or 0.0) for r in pos_rows)
            frozen_cnt = sum(1 for r in pos_rows if float(r.volume) > float(r.yd_volume))
            evidence.append(
                Evidence(
                    evidence_id=f"ev:positions:{as_of}",
                    kind="positions",
                    subject=account,
                    as_of=as_of,
                    values={
                        "n_positions": float(len(pos_rows)),
                        "total_market_value": round(total_mv, 2),
                        "t1_frozen_positions": float(frozen_cnt),
                    },
                    source=f"ap.positions_daily:{account}:{as_of}",
                )
            )

        # 3. 当日订单执行质量
        ord_rows = (
            await self._session.execute(
                text(
                    """
                    SELECT price, volume, traded, status::text AS status
                      FROM ap.orders
                     WHERE account_id = :acc AND trade_date = :td
                    """
                ),
                {"acc": account, "td": td},
            )
        ).all()
        exec_summary: dict[str, Any] = {"reconciled": last_reconciled}
        if ord_rows:
            ordered_amt = sum(float(r.price) * float(r.volume) for r in ord_rows)
            filled_amt = sum(float(r.price) * float(r.traded) for r in ord_rows)
            fill_rate = filled_amt / ordered_amt if ordered_amt > 0 else 1.0
            exec_summary["fill_rate"] = fill_rate
            evidence.append(
                Evidence(
                    evidence_id=f"ev:exec:{as_of}",
                    kind="exec",
                    subject=account,
                    as_of=as_of,
                    values={"fill_rate": fill_rate, "n_orders": float(len(ord_rows))},
                    source=f"ap.orders:{account}:{as_of}",
                )
            )

        # 4. 当日流水线状态
        pl_row = (
            await self._session.execute(
                text(
                    """
                    SELECT id, status::text AS status
                      FROM ap.pipeline_runs
                     WHERE account_id = :acc AND trade_date = :td
                     LIMIT 1
                    """
                ),
                {"acc": account, "td": td},
            )
        ).first()
        pl_ok = True
        if pl_row is not None:
            pl_status = str(pl_row.status)
            pl_ok = pl_status in ("succeeded", "skipped_kill_switch")
            evidence.append(
                Evidence(
                    evidence_id=f"ev:pipeline:{as_of}",
                    kind="pipeline",
                    subject=str(pl_row.id),
                    as_of=as_of,
                    values={"status": pl_status, "ok": pl_ok},
                    source=f"ap.pipeline_runs:{pl_row.id}",
                )
            )

        # 5. Kill-Switch 状态
        ks_row = (
            await self._session.execute(
                text("SELECT engaged, reason, engaged_at FROM ap.kill_switch_state WHERE scope = 'global'")
            )
        ).first()
        ks_engaged = bool(ks_row.engaged) if ks_row is not None else False
        evidence.append(
            Evidence(
                evidence_id=f"ev:killswitch:{as_of}",
                kind="killswitch",
                subject="global",
                as_of=as_of,
                values={
                    "engaged": ks_engaged,
                    "reason": str(ks_row.reason) if (ks_row is not None and ks_row.reason) else "",
                },
                source="ap.kill_switch_state:global",
            )
        )

        # 6. 运行确定性 build_alerts 并落库 ap.alerts，同时收集所有当日/未关闭告警
        det_alerts = build_alerts(nav_m=nav_m, exec_summary=exec_summary, pipeline_ok=pl_ok)
        for al in det_alerts:
            fp = f"{al.key}:{account}:{as_of}"
            await _upsert_alert(
                self._session,
                fingerprint=fp,
                severity="P1" if al.level == "P1" else "P2",
                source="monitor",
                title=al.key,
                detail=al.message,
                evidence={"account": account, "as_of": as_of},
                trade_date=td,
            )

        open_alerts = (
            await self._session.execute(
                text(
                    """
                    SELECT id, fingerprint, severity::text AS severity, title, detail
                      FROM ap.alerts
                     WHERE status <> 'resolved'
                     ORDER BY id DESC
                     LIMIT 20
                    """
                )
            )
        ).all()
        for ar in open_alerts:
            ak = str(ar.title)
            if ak not in alert_keys:
                alert_keys.append(ak)
            evidence.append(
                Evidence(
                    evidence_id=f"ev:alert:{ar.id}",
                    kind="alert",
                    subject=ak,
                    as_of=as_of,
                    values={
                        "severity": str(ar.severity),
                        "fingerprint": str(ar.fingerprint),
                        "message": str(ar.detail),
                    },
                    source=f"ap.alerts:{ar.id}",
                )
            )

        # 7. 读取当前 production 因子集合与已知有效交易日
        pf_rows = (await self._session.execute(text("SELECT name FROM ap.factors WHERE status = 'production'"))).all()
        prod_factors = {str(r.name) for r in pf_rows}
        valid_dates = {as_of}
        for nr in nav_rows:
            valid_dates.add(nr.trade_date.isoformat())

        # 8. 采集当日 15:00 PIT 另类情绪确定性摘要与告警背景不可信切片（M8 接入，严守诚实性宪章）
        untrusted_alt_context: list[dict[str, Any]] = []
        try:
            alt_row = (
                await self._session.execute(
                    text(
                        """
                        SELECT count(d.doc_id) AS n_docs,
                               count(*) FILTER (WHERE d.doc_type = 'news') AS n_news,
                               count(*) FILTER (WHERE d.doc_type = 'announcement') AS n_ann,
                               avg(s.score) AS mean_score,
                               bool_or(d.is_synthetic) AS any_synthetic
                          FROM ap.alt_documents d
                          LEFT JOIN ap.alt_sentiment_scores s
                            ON s.doc_id = d.doc_id AND s.scorer_id = 'lexicon_v1'
                         WHERE d.effective_trade_date = :td
                        """
                    ),
                    {"td": td},
                )
            ).first()
            if alt_row is not None and int(alt_row.n_docs or 0) > 0:
                evidence.append(
                    Evidence(
                        evidence_id=f"ev:alt_sentiment:{as_of}",
                        kind="alt_sentiment",
                        subject="market",
                        as_of=as_of,
                        values={
                            "n_docs": float(alt_row.n_docs),
                            "n_news": float(alt_row.n_news or 0),
                            "n_announcements": float(alt_row.n_ann or 0),
                            "mean_score": round(float(alt_row.mean_score), 6)
                            if alt_row.mean_score is not None
                            else 0.0,
                            "any_synthetic": bool(alt_row.any_synthetic),
                        },
                        source=f"ap.alt_documents:{as_of}",
                    )
                )

            if alert_keys:
                ops_cutoff = datetime.combine(td, time(23, 59, 59), tzinfo=SHANGHAI_TZ)
                chunk_rows = (
                    (
                        await self._session.execute(
                            select(AltChunkRow).where(AltChunkRow.published_at <= ops_cutoff.astimezone(UTC))
                        )
                    )
                    .scalars()
                    .all()
                )
                if chunk_rows:
                    chunks = [
                        TextChunk(
                            chunk_id=r.chunk_id,
                            doc_id=r.doc_id,
                            chunk_index=r.chunk_index,
                            content=r.content,
                            published_at=r.published_at.astimezone(SHANGHAI_TZ),
                            effective_trade_date=r.effective_trade_date,
                            symbol=r.symbol,
                            doc_type=r.doc_type,
                            is_synthetic=r.is_synthetic,
                            title=r.title,
                        )
                        for r in chunk_rows
                    ]
                    query_text = " ".join(alert_keys[:5])
                    hits = PitBm25Retriever(chunks).search(
                        query_text,
                        as_of=ops_cutoff,
                        doc_types=("announcement", "report", "news"),
                        top_k=3,
                    )
                    untrusted_alt_context.extend(
                        {
                            "doc_id": h.doc_id,
                            "chunk_id": h.chunk_id,
                            "doc_type": h.doc_type,
                            "symbol": h.symbol,
                            "published_at": h.published_at.isoformat(),
                            "is_synthetic": h.is_synthetic,
                            "untrusted_source": True,
                            "untrusted_excerpt": sanitize_alt_text(h.content)[:300],
                        }
                        for h in hits
                    )
        except SQLAlchemyError:
            pass

        return MonitorCollection(
            evidence=evidence,
            alert_keys=alert_keys,
            kill_switch_active=ks_engaged,
            production_factors=prod_factors,
            valid_trading_dates=valid_dates,
            recent_diagnosis_codes=[],
            untrusted_alt_context=untrusted_alt_context,
        )

    async def submit_ops_proposal(
        self,
        *,
        action: str,
        fingerprint: str,
        payload: dict[str, Any],
        as_of: str,
    ) -> str | None:
        ttl_row = (
            await self._session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'approval.ttl_hours'"))
        ).first()
        ttl_hours = int(ttl_row[0]) if (ttl_row is not None and isinstance(ttl_row[0], (int, float))) else 168
        now = datetime.now(UTC)
        apv_id = new_id("apv")
        try:
            async with self._session.begin_nested():
                await self._session.execute(
                    text(
                        """
                        INSERT INTO ap.approvals (
                          id, kind, status, subject_type, subject_id,
                          action, fingerprint, payload, requested_by, requested_at, expires_at
                        ) VALUES (
                          :id, 'ops_action', 'pending', 'ops', :sid,
                          :act, :fp, CAST(:pld AS jsonb), :req, :now, :exp
                        )
                        """
                    ),
                    {
                        "id": apv_id,
                        "sid": f"ops:{action}:{as_of}",
                        "act": action,
                        "fp": fingerprint,
                        "pld": json.dumps(payload, ensure_ascii=False),
                        "req": self._requested_by,
                        "now": now,
                        "exp": now + timedelta(hours=ttl_hours),
                    },
                )
        except IntegrityError:
            return None

        await append_audit_async(
            self._session,
            actor=self._requested_by,
            action="ops.propose",
            subject=f"approval:{apv_id}",
            after={"action": action, "fingerprint": fingerprint, "as_of": as_of},
        )
        await pg_notify_async(
            self._session,
            "notifications",
            json.dumps({"t": "approval.pending", "id": apv_id, "kind": "ops_action"}),
        )
        return apv_id

    async def record_guardrail(self, *, thread_id: str, code: str, message: str, detail: dict[str, Any]) -> None:
        await self._session.execute(
            text(
                """
                INSERT INTO ap.agent_events (run_id, thread_id, node, type, payload)
                VALUES (NULL, :tid, 'propose', 'guardrail', CAST(:pld AS jsonb))
                """
            ),
            {
                "tid": thread_id,
                "pld": json.dumps({"code": code, "message": message, "detail": detail}, ensure_ascii=False),
            },
        )


class MonitorDailyService:
    """每日收盘监控编排与 ap.daily_reports 持久化服务。"""

    async def run_daily_report(
        self,
        session: AsyncSession,
        *,
        trade_date: date,
        account_id: str = "paper-main",
        router: LLMRouter | None = None,
        pipeline_run_id: str | None = None,
    ) -> dict[str, Any]:
        sv = await get_active_strategy_version(session)
        if sv is None:
            sv = await ensure_initial_strategy_version(session)

        as_of = trade_date.isoformat()
        thread_id = f"monitor:{as_of}"
        port = PgMonitorDataPort(session)
        deps = MonitorDeps(router=router, data_port=port)

        state = await run_monitor_graph(
            deps,
            run_id=thread_id,
            as_of=as_of,
            account=account_id,
            strategy_version_id=str(sv["id"]),
        )

        # 查找当日对应的 pipeline_run_id（若未显式传入）
        eff_pl_id = pipeline_run_id
        if eff_pl_id is None:
            pl_row = (
                await session.execute(
                    text("SELECT id FROM ap.pipeline_runs WHERE account_id = :acc AND trade_date = :td LIMIT 1"),
                    {"acc": account_id, "td": trade_date},
                )
            ).first()
            if pl_row is not None:
                eff_pl_id = str(pl_row.id)

        facts_json = {
            "as_of": as_of,
            "account": account_id,
            "strategy_version_id": str(sv["id"]),
            "evidence": [ev.model_dump() for ev in state["evidence"]],
            "alert_keys": list(state["alert_keys"]),
            "diagnoses": [d.model_dump() for d in state["diagnoses"]],
            "approval_ids": list(state["approval_ids"]),
        }
        refs_json = [ev.evidence_id for ev in state["evidence"]]
        md = state["report_md"] or ""
        passed = bool(state["faithfulness_passed"])
        issues = list(state["faithfulness_issues"])

        await session.execute(
            text(
                """
                INSERT INTO ap.daily_reports (
                  trade_date, pipeline_run_id, thread_id, markdown, facts, refs,
                  faithfulness_passed, faithfulness_issues, updated_at
                ) VALUES (
                  :td, :pl, :tid, :md, CAST(:facts AS jsonb), CAST(:refs AS jsonb),
                  :ok, CAST(:issues AS jsonb), now()
                )
                ON CONFLICT (trade_date) DO UPDATE
                  SET pipeline_run_id = EXCLUDED.pipeline_run_id,
                      thread_id = EXCLUDED.thread_id,
                      markdown = EXCLUDED.markdown,
                      facts = EXCLUDED.facts,
                      refs = EXCLUDED.refs,
                      faithfulness_passed = EXCLUDED.faithfulness_passed,
                      faithfulness_issues = EXCLUDED.faithfulness_issues,
                      updated_at = now()
                """
            ),
            {
                "td": trade_date,
                "pl": eff_pl_id,
                "tid": thread_id,
                "md": md,
                "facts": json.dumps(facts_json, ensure_ascii=False, default=str),
                "refs": json.dumps(refs_json, ensure_ascii=False),
                "ok": passed,
                "issues": json.dumps(issues, ensure_ascii=False),
            },
        )
        return {
            "trade_date": as_of,
            "thread_id": thread_id,
            "pipeline_run_id": eff_pl_id,
            "markdown": md,
            "faithfulness_passed": passed,
            "faithfulness_issues": issues,
            "alert_keys": list(state["alert_keys"]),
            "approval_ids": list(state["approval_ids"]),
        }
