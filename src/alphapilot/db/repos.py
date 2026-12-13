"""Postgres 工具仓储与 LLM 计费存储实现（实现 tools.context / llm.accounting 协议）。

严守 R10 & G4：本模块严禁定义或调用任何审批决策（decide）方法，审批决策仅存在于 services/approvals*。
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any, Literal

from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from alphapilot.core.clock import CN_TZ, Clock, SystemClock
from alphapilot.core.ids import new_id
from alphapilot.db.audit import PgAuditSink, append_audit_sync
from alphapilot.db.engine import set_tx_vars_sync
from alphapilot.db.ledger import PgLedger
from alphapilot.llm.accounting import BudgetReservation, CallOutcome, LLMCallRecord
from alphapilot.llm.config import BudgetCfg
from alphapilot.llm.errors import LLMBudgetExceeded
from alphapilot.llm.prices import PRICE_VERSION
from alphapilot.llm.types import Usage
from alphapilot.tools.context import (
    ApprovalRecord,
    BacktestRecord,
    FactorRecord,
)
from alphapilot.tools.errors import ToolErrorCode, ToolFailure


def _cn_day_utc_bounds(day: date) -> tuple[datetime, datetime]:
    start_cn = datetime.combine(day, time.min, tzinfo=CN_TZ)
    return start_cn.astimezone(UTC), (start_cn + timedelta(days=1)).astimezone(UTC)


def _sha256_text(text_val: str) -> str:
    return hashlib.sha256(text_val.encode("utf-8")).hexdigest()


def _row_to_approval(row: Any) -> ApprovalRecord:
    dec = row.decision if isinstance(row.decision, dict) else {}
    sel = dec.get("selected_candidate_keys") or []
    names = dec.get("names") or {}
    gate_val = str(row.gate) if row.gate is not None else ("ops" if str(row.kind) == "ops_action" else "register")
    return ApprovalRecord(
        approval_id=str(row.id),
        run_id=str(row.subject_run_id or row.subject_id),
        gate=gate_val,  # type: ignore[arg-type]
        round=int(row.round),
        status=str(row.status),  # type: ignore[arg-type]
        payload=dict(row.payload) if isinstance(row.payload, dict) else {},
        selected_candidate_keys=tuple(str(k) for k in sel),
        names={str(k): str(v) for k, v in names.items()} if isinstance(names, dict) else {},
        decided_by=str(row.decided_by) if row.decided_by is not None else None,
        reason=str(row.reason) if row.reason is not None else None,
        created_at=row.requested_at,
    )


class PgApprovalReader:
    """受限 Postgres 审批仓储（G4：仅读与幂等创建 pending，无任何审批决策方法）。"""

    def __init__(self, session_factory: sessionmaker[Session], *, clock: Clock | None = None) -> None:
        self._sf = session_factory
        self._clock: Clock = clock if clock is not None else SystemClock()

    def get(self, approval_id: str) -> ApprovalRecord | None:
        with self._sf() as session:
            row = session.execute(
                text("SELECT * FROM ap.approvals WHERE id = :id"),
                {"id": approval_id},
            ).first()
            return _row_to_approval(row) if row is not None else None

    def set_interrupt_id(self, approval_id: str, interrupt_id: str) -> None:
        """写入 LangGraph interrupt_id（ap_tools 唯一获准更新的列）。"""
        with self._sf() as session:
            session.execute(
                text("UPDATE ap.approvals SET interrupt_id = :iid WHERE id = :id AND status = 'pending'"),
                {"iid": interrupt_id, "id": approval_id},
            )
            session.commit()

    def _resolve_ttl_and_requester(
        self,
        session: Session,
        *,
        subject_run_id: str | None,
        gate: str,
    ) -> tuple[int, str]:
        ttl_hours = 168
        requested_by = f"agent:{gate}"
        if subject_run_id is not None:
            rrow = session.execute(
                text("SELECT cfg, created_by FROM ap.research_runs WHERE id = :rid"),
                {"rid": subject_run_id},
            ).first()
            if rrow is not None:
                cfg = rrow[0] if isinstance(rrow[0], dict) else {}
                ttl_raw = cfg.get("approval_ttl_hours")
                if isinstance(ttl_raw, (int, float)) and ttl_raw > 0:
                    ttl_hours = int(ttl_raw)
                requested_by = str(rrow[1])
        else:
            srow = session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'approval.ttl_hours'")).first()
            if srow is not None and isinstance(srow[0], (int, float)):
                ttl_hours = int(srow[0])
        return ttl_hours, requested_by

    @staticmethod
    def _insert_approval_items(session: Session, apv_id: str, payload_dict: Mapping[str, Any]) -> None:
        candidates = payload_dict.get("candidates", [])
        if not isinstance(candidates, list):
            return
        for idx, item in enumerate(candidates):
            if not isinstance(item, dict):
                continue
            tid = item.get("trial_id")
            fid = item.get("factor_id")
            chash = str(item.get("canonical_hash") or "")
            if (tid is None and fid is None) or len(chash) != 64:
                continue
            hf_list = item.get("hard_fail") or []
            hf_reasons = [str(x) for x in hf_list] if isinstance(hf_list, list) else []
            hard_fail = bool(hf_reasons) or (item.get("approvable") is False)
            session.execute(
                text(
                    """
                    INSERT INTO ap.approval_items (
                      approval_id, item_no, trial_id, factor_id,
                      canonical_hash, hard_fail, hard_fail_reasons
                    ) VALUES (
                      :aid, :no, :tid, :fid, :chash, :hf, :reasons
                    )
                    """
                ),
                {
                    "aid": apv_id,
                    "no": idx,
                    "tid": int(tid) if isinstance(tid, int) else None,
                    "fid": int(fid) if isinstance(fid, int) else None,
                    "chash": chash,
                    "hf": hard_fail,
                    "reasons": hf_reasons,
                },
            )

    def _find_existing_pending(
        self,
        session: Session,
        *,
        kind: str,
        run_id: str,
        gate: str,
        round_num: int,
        fingerprint: str | None,
    ) -> Any:
        if kind in ("holdout", "register"):
            return session.execute(
                text(
                    """
                    SELECT * FROM ap.approvals
                     WHERE subject_run_id = :run_id AND gate = :gate AND round = :round
                       AND kind IN ('holdout', 'register')
                     LIMIT 1
                    """
                ),
                {"run_id": run_id, "gate": gate, "round": round_num},
            ).first()
        if fingerprint is not None:
            return session.execute(
                text("SELECT * FROM ap.approvals WHERE fingerprint = :fp AND status = 'pending' LIMIT 1"),
                {"fp": fingerprint},
            ).first()
        return None

    def ensure_pending(
        self,
        *,
        run_id: str,
        gate: Literal["holdout", "register", "ops"],
        round: int,
        payload: Mapping[str, Any],
    ) -> ApprovalRecord:
        kind = "ops_action" if gate == "ops" else gate
        subject_type = "ops" if gate == "ops" else "run"
        subject_run_id = None if gate == "ops" else run_id
        db_gate = None if gate == "ops" else gate
        fingerprint = str(payload.get("fingerprint") or "") or None
        action = str(payload.get("action") or "") or None
        now = self._clock.now_utc()

        with self._sf() as session:
            try:
                existing = self._find_existing_pending(
                    session, kind=kind, run_id=run_id, gate=gate, round_num=round, fingerprint=fingerprint
                )
                if existing is not None:
                    return _row_to_approval(existing)

                ttl_hours, requested_by = self._resolve_ttl_and_requester(
                    session, subject_run_id=subject_run_id, gate=gate
                )
                expires_raw = payload.get("expires_at")
                expires_at = now + timedelta(hours=ttl_hours)
                if isinstance(expires_raw, str):
                    try:
                        expires_at = datetime.fromisoformat(expires_raw)
                    except ValueError:
                        expires_at = now + timedelta(hours=ttl_hours)

                apv_id = new_id("apv")
                payload_dict = dict(payload)
                inserted = session.execute(
                    text(
                        """
                        INSERT INTO ap.approvals (
                          id, kind, status, subject_type, subject_id,
                          subject_run_id, gate, round, action, fingerprint,
                          payload, requested_by, requested_at, expires_at
                        ) VALUES (
                          :id, CAST(:kind AS ap.approval_kind), 'pending', CAST(:st AS ap.subject_type), :sid,
                          :srun, :gate, :round, :action, :fp,
                          CAST(:payload AS jsonb), :req_by, :req_at, :exp_at
                        )
                        ON CONFLICT DO NOTHING
                        RETURNING *
                        """
                    ),
                    {
                        "id": apv_id,
                        "kind": kind,
                        "st": subject_type,
                        "sid": run_id,
                        "srun": subject_run_id,
                        "gate": db_gate,
                        "round": round,
                        "action": action,
                        "fp": fingerprint,
                        "payload": json.dumps(payload_dict, ensure_ascii=False, default=str),
                        "req_by": requested_by,
                        "req_at": now,
                        "exp_at": expires_at,
                    },
                ).first()

                if inserted is None:
                    ex2 = self._find_existing_pending(
                        session, kind=kind, run_id=run_id, gate=gate, round_num=round, fingerprint=fingerprint
                    )
                    if ex2 is None:
                        raise RuntimeError("ensure_pending 插入冲突且未能定位既有审批单")
                    session.commit()
                    return _row_to_approval(ex2)

                self._insert_approval_items(session, apv_id, payload_dict)
                append_audit_sync(
                    session,
                    actor=requested_by,
                    action="approval.create",
                    subject=f"approval:{apv_id}",
                    after={"kind": kind, "run_id": run_id, "round": round},
                )
                session.commit()
                return _row_to_approval(inserted)
            except Exception:
                session.rollback()
                raise

    def next_round(self, *, run_id: str, gate: Literal["holdout", "register", "ops"]) -> int:
        with self._sf() as session:
            val = session.execute(
                text(
                    """
                    SELECT coalesce(max(round) + 1, 0)
                      FROM ap.approvals
                     WHERE subject_run_id = :run_id AND gate = :gate
                    """
                ),
                {"run_id": run_id, "gate": gate},
            ).scalar_one()
            return int(val)

    def has_fingerprint(self, fingerprint: str) -> bool:
        with self._sf() as session:
            val = session.execute(
                text("SELECT 1 FROM ap.approvals WHERE fingerprint = :fp AND status = 'pending' LIMIT 1"),
                {"fp": fingerprint},
            ).first()
            return val is not None


class PgFactorRepo:
    """Postgres 因子仓储（实现 tools.context.FactorRepository）。"""

    def __init__(self, session_factory: sessionmaker[Session], *, clock: Clock | None = None) -> None:
        self._sf = session_factory
        self._clock: Clock = clock if clock is not None else SystemClock()

    @staticmethod
    def _to_record(row: Any) -> FactorRecord:
        return FactorRecord(
            factor_id=int(row.id),
            name=str(row.name),
            expr=str(row.expr or ""),
            canonical_hash=(str(row.canonical_hash).strip() if row.canonical_hash is not None else ""),
            kind=str(row.kind),  # type: ignore[arg-type]
            status=str(row.status),  # type: ignore[arg-type]
            trial_id=int(row.origin_trial_id) if row.origin_trial_id is not None else None,
            rationale=str(row.description or ""),
            run_id=str(row.origin_run_id) if row.origin_run_id is not None else None,
        )

    def list_research_visible(self) -> list[FactorRecord]:
        with self._sf() as session:
            rows = session.execute(text("SELECT * FROM ap.factors WHERE status = 'production' ORDER BY id ASC")).all()
            return [self._to_record(r) for r in rows]

    def list_correlation_targets(self) -> list[FactorRecord]:
        with self._sf() as session:
            rows = session.execute(
                text(
                    """
                    SELECT * FROM ap.factors
                     WHERE status IN ('production', 'approved') AND expr IS NOT NULL AND expr <> ''
                     ORDER BY id ASC
                    """
                )
            ).all()
            return [self._to_record(r) for r in rows]

    def propose_candidates(
        self,
        *,
        run_id: str,
        items: Sequence[tuple[int, str, str, str, str]],
    ) -> list[FactorRecord]:
        with self._sf() as session:
            try:
                run_row = session.execute(
                    text(
                        """
                        SELECT r.snapshot_id, r.created_by, s.is_synthetic
                          FROM ap.research_runs r
                          JOIN ap.data_snapshots s ON s.id = r.snapshot_id
                         WHERE r.id = :rid
                        """
                    ),
                    {"rid": run_id},
                ).first()
                snap_id = str(run_row[0]) if run_row is not None else None
                created_by = str(run_row[1]) if run_row is not None else "agent:gate_register"
                is_syn = bool(run_row[2]) if run_row is not None else False

                created: list[FactorRecord] = []
                for tid, name, expr, chash, rat in items:
                    row = session.execute(
                        text(
                            """
                            INSERT INTO ap.factors (
                              name, kind, expr, canonical_hash, canonical_version,
                              description, status, origin_run_id, origin_trial_id,
                              snapshot_id, is_synthetic, created_by
                            ) VALUES (
                              :name, 'dsl', :expr, :chash, 1,
                              :desc, 'candidate', :run_id, :tid,
                              :snap, :syn, :cby
                            )
                            RETURNING *
                            """
                        ),
                        {
                            "name": name,
                            "expr": expr,
                            "chash": chash,
                            "desc": rat,
                            "run_id": run_id,
                            "tid": tid,
                            "snap": snap_id,
                            "syn": is_syn,
                            "cby": created_by,
                        },
                    ).one()
                    session.execute(
                        text(
                            """
                            INSERT INTO ap.factor_events (factor_id, event, from_status, to_status, actor, reason)
                            VALUES (:fid, 'proposed', NULL, 'candidate', :actor, :reason)
                            """
                        ),
                        {"fid": int(row.id), "actor": created_by, "reason": rat},
                    )
                    created.append(self._to_record(row))
                session.commit()
                return created
            except IntegrityError as exc:
                session.rollback()
                raise ToolFailure(f"因子名称或表达式冲突：{exc.orig}", code=ToolErrorCode.CONFLICT) from exc
            except Exception:
                session.rollback()
                raise

    def approve_for_register(
        self,
        *,
        approval_id: str,
        selected_keys: Sequence[str],
        names: Mapping[str, str],
        proposed_items: Sequence[Mapping[str, Any]],
    ) -> list[FactorRecord]:
        by_key: dict[str, Mapping[str, Any]] = {
            str(it.get("candidate_key") or str(it.get("canonical_hash", ""))[:12]): it for it in proposed_items
        }
        now = self._clock.now_utc()
        with self._sf() as session:
            try:
                apv_row = session.execute(
                    text("SELECT decided_by, reason, subject_run_id FROM ap.approvals WHERE id = :id"),
                    {"id": approval_id},
                ).first()
                actor = str(apv_row[0]) if (apv_row is not None and apv_row[0]) else "agent:register"
                reason = str(apv_row[1]) if (apv_row is not None and apv_row[1]) else "register approved"
                run_id = str(apv_row[2]) if (apv_row is not None and apv_row[2]) else None

                set_tx_vars_sync(session, actor=actor, approval_id=approval_id, reason=reason)
                updated: list[FactorRecord] = []
                for key in selected_keys:
                    item = by_key.get(key)
                    if item is None:
                        continue
                    fid = int(item["factor_id"])
                    final_name = names.get(key) or str(item.get("suggested_name") or "")
                    # 查找该 run 的 holdout trial
                    ho_tid: int | None = None
                    chash = str(item.get("canonical_hash") or "")
                    if run_id and len(chash) == 64:
                        hrow = session.execute(
                            text(
                                """
                                SELECT id FROM ap.trials
                                 WHERE run_id = :rid AND "window" = 'HOLDOUT'
                                   AND tool = 'holdout.evaluate' AND canonical_hash = :ch
                                 ORDER BY id DESC LIMIT 1
                                """
                            ),
                            {"rid": run_id, "ch": chash},
                        ).first()
                        if hrow is not None:
                            ho_tid = int(hrow[0])

                    row = session.execute(
                        text(
                            """
                            UPDATE ap.factors
                               SET name = coalesce(nullif(:name, ''), name),
                                   status = 'approved',
                                   approved_at = coalesce(approved_at, :now),
                                   holdout_trial_id = coalesce(:ho_tid, holdout_trial_id)
                             WHERE id = :fid AND status = 'candidate'
                            RETURNING *
                            """
                        ),
                        {"name": final_name, "now": now, "ho_tid": ho_tid, "fid": fid},
                    ).first()
                    if row is None:
                        # 幂等重入：可能已经 approved
                        ex = session.execute(
                            text("SELECT * FROM ap.factors WHERE id = :fid"),
                            {"fid": fid},
                        ).first()
                        if ex is not None:
                            updated.append(self._to_record(ex))
                    else:
                        updated.append(self._to_record(row))
                session.commit()
                return updated
            except IntegrityError as exc:
                session.rollback()
                raise ToolFailure(f"因子名称冲突：{exc.orig}", code=ToolErrorCode.CONFLICT) from exc
            except Exception:
                session.rollback()
                raise


class PgBacktestRepo:
    """Postgres 回测仓储（实现 tools.context.BacktestRepository）。"""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory

    @staticmethod
    def _to_record(row: Any) -> BacktestRecord:
        cfg = row.config if isinstance(row.config, dict) else {}
        return BacktestRecord(
            backtest_id=str(row.id),
            run_id=str(row.run_id) if row.run_id is not None else None,
            trial_id=int(cfg.get("src_trial_id", row.trial_id or 0)),
            bt_trial_id=int(row.trial_id or 0),
            window=str(row.window),  # type: ignore[arg-type]
            method=str(cfg.get("method", "top_n")),
            top_n=int(cfg.get("top_n", 20)),
            n_quantiles=int(cfg.get("n_quantiles", 5)),
            idempotency_key=str(cfg.get("idempotency_key", "")),
            metrics=dict(row.metrics) if isinstance(row.metrics, dict) else {},
            nav_path=str(row.nav_path) if row.nav_path else None,
        )

    def find_by_idempotency_key(self, idempotency_key: str) -> BacktestRecord | None:
        with self._sf() as session:
            row = session.execute(
                text("SELECT * FROM ap.backtests WHERE config->>'idempotency_key' = :k LIMIT 1"),
                {"k": idempotency_key},
            ).first()
            return self._to_record(row) if row is not None else None

    def get(self, backtest_id: str) -> BacktestRecord | None:
        with self._sf() as session:
            row = session.execute(
                text("SELECT * FROM ap.backtests WHERE id = :id"),
                {"id": backtest_id},
            ).first()
            return self._to_record(row) if row is not None else None

    def save(self, record: BacktestRecord) -> BacktestRecord:
        existing = self.find_by_idempotency_key(record.idempotency_key)
        if existing is not None:
            return existing

        cfg = {
            "method": record.method,
            "top_n": record.top_n,
            "n_quantiles": record.n_quantiles,
            "src_trial_id": record.trial_id,
            "idempotency_key": record.idempotency_key,
        }
        cfg_json = json.dumps(cfg, sort_keys=True)
        cfg_hash = _sha256_text(cfg_json)
        kind = "factor_topn" if record.method == "top_n" else "factor_quantile"
        nav_path = record.nav_path or f"outputs/backtests/{record.backtest_id}/nav.parquet"
        nav_sha = _sha256_text(nav_path)
        ev_level = "IS" if record.window == "IS" else "PSEUDO_OOS"

        with self._sf() as session:
            trow = session.execute(
                text(
                    """
                    SELECT t.snapshot_id, t.actor, s.is_synthetic
                      FROM ap.trials t
                      JOIN ap.data_snapshots s ON s.id = t.snapshot_id
                     WHERE t.id = :tid
                    """
                ),
                {"tid": record.bt_trial_id or record.trial_id},
            ).first()
            snap_id = str(trow[0]) if trow is not None else ""
            created_by = str(trow[1]) if trow is not None else "agent:backtest"
            is_syn = bool(trow[2]) if trow is not None else False

            session.execute(
                text(
                    """
                    INSERT INTO ap.backtests (
                      id, kind, run_id, trial_id, "window", snapshot_id,
                      config, config_hash, metrics, nav_path, nav_sha256,
                      manifest, evidence_level, is_synthetic, created_by
                    ) VALUES (
                      :id, :kind, :run_id, :tid, :win, :snap,
                      CAST(:cfg AS jsonb), :chash, CAST(:metrics AS jsonb), :nav_path, :nav_sha,
                      CAST(:manifest AS jsonb), CAST(:ev AS ap.evidence_level), :syn, :cby
                    )
                    """
                ),
                {
                    "id": record.backtest_id,
                    "kind": kind,
                    "run_id": record.run_id,
                    "tid": record.bt_trial_id,
                    "win": record.window,
                    "snap": snap_id,
                    "cfg": cfg_json,
                    "chash": cfg_hash,
                    "metrics": json.dumps(record.metrics, ensure_ascii=False, default=str),
                    "nav_path": nav_path,
                    "nav_sha": nav_sha,
                    "manifest": json.dumps({"backtest_id": record.backtest_id, "window": record.window}),
                    "ev": ev_level,
                    "syn": is_syn,
                    "cby": created_by,
                },
            )
            session.commit()
        return record


class PgEventSink:
    """Postgres 事件写入器（写入 ap.agent_events 并由触发器自动 NOTIFY run_events）。"""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory

    def emit(
        self,
        *,
        run_id: str | None,
        node: str,
        event_type: str,
        payload: Mapping[str, Any],
    ) -> None:
        if run_id is None:
            return
        with self._sf() as session:
            session.execute(
                text(
                    """
                    INSERT INTO ap.agent_events (run_id, thread_id, node, type, payload)
                    VALUES (:rid, :tid, :node, CAST(:etype AS ap.event_type), CAST(:payload AS jsonb))
                    """
                ),
                {
                    "rid": run_id,
                    "tid": run_id,
                    "node": node,
                    "etype": event_type,
                    "payload": json.dumps(dict(payload), ensure_ascii=False, default=str),
                },
            )
            session.commit()


class PgOpsDataStore:
    """Postgres 只读运维数据源（实现 tools.context.OpsDataStore）。"""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory

    def get_trade_state(self, account: str) -> dict[str, Any] | None:
        with self._sf() as session:
            row = session.execute(
                text("SELECT * FROM ap.paper_accounts WHERE id = :aid"),
                {"aid": account},
            ).first()
            if row is None:
                return None
            nav = session.execute(
                text("SELECT * FROM ap.nav_daily WHERE account_id = :aid ORDER BY trade_date DESC LIMIT 1"),
                {"aid": account},
            ).first()
            return {
                "account_id": str(row.id),
                "status": str(row.status),
                "cash": float(row.cash),
                "last_trade_date": row.last_trade_date.isoformat() if row.last_trade_date else None,
                "latest_nav": float(nav.nav) if nav is not None else 1.0,
                "reconciled": bool(nav.reconciled) if nav is not None else True,
            }

    def list_orders(
        self,
        *,
        account: str,
        trade_date: date | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]] | None:
        with self._sf() as session:
            exists = session.execute(
                text("SELECT 1 FROM ap.paper_accounts WHERE id = :aid"),
                {"aid": account},
            ).first()
            if exists is None:
                return None
            rows = session.execute(
                text(
                    """
                    SELECT * FROM ap.orders
                     WHERE account_id = :aid
                       AND (CAST(:td AS date) IS NULL OR trade_date = :td)
                       AND (CAST(:st AS text) IS NULL OR status = CAST(:st AS ap.oms_status))
                     ORDER BY id DESC
                     LIMIT :lim
                    """
                ),
                {
                    "aid": account,
                    "td": trade_date,
                    "st": None if status in (None, "all") else status,
                    "lim": limit,
                },
            ).all()
            return [
                {
                    "client_order_id": str(r.client_order_id),
                    "symbol": str(r.symbol),
                    "direction": str(r.direction),
                    "price": float(r.price),
                    "volume": float(r.volume),
                    "traded": float(r.traded),
                    "status": str(r.status),
                    "ts": r.created_at.isoformat(),
                }
                for r in rows
            ]

    def list_alerts(
        self,
        *,
        status: str | None = None,
        severity: str | None = None,
        since: date | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        with self._sf() as session:
            rows = session.execute(
                text(
                    """
                    SELECT * FROM ap.alerts
                     WHERE (CAST(:st AS text) IS NULL OR status = CAST(:st AS ap.alert_status))
                       AND (CAST(:sev AS text) IS NULL OR severity = CAST(:sev AS ap.alert_severity))
                       AND (CAST(:since AS date) IS NULL OR coalesce(trade_date, last_seen::date) >= :since)
                     ORDER BY last_seen DESC
                     LIMIT :lim
                    """
                ),
                {
                    "st": None if status in (None, "all") else status,
                    "sev": severity,
                    "since": since,
                    "lim": limit,
                },
            ).all()
            return [
                {
                    "id": int(r.id),
                    "fingerprint": str(r.fingerprint),
                    "severity": str(r.severity),
                    "status": str(r.status),
                    "source": str(r.source),
                    "title": str(r.title),
                    "detail": str(r.detail),
                    "count": int(r._mapping["count"]),
                    "last_seen": r.last_seen.isoformat(),
                }
                for r in rows
            ]

    def list_factor_health(self, *, factor: str | None = None, recent: int = 6) -> list[dict[str, Any]] | None:
        _ = (factor, recent)
        return []

    def get_report_text(self, *, kind: Literal["daily_report", "run_report"], report_id: str) -> str | None:
        with self._sf() as session:
            if kind == "run_report":
                row = session.execute(
                    text("SELECT markdown_rendered FROM ap.research_reports WHERE run_id = :rid"),
                    {"rid": report_id},
                ).first()
                return str(row[0]) if row is not None else None
            row = session.execute(
                text("SELECT markdown FROM ap.daily_reports WHERE trade_date = CAST(:td AS date)"),
                {"td": report_id},
            ).first()
            return str(row[0]) if row is not None else None


class PgAccountingStore:
    """Postgres 版 LLM 计费与预算预留存储（实现 llm.accounting.AccountingStore）。"""

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._sf = session_factory

    def reserve(
        self,
        *,
        run_id: str | None,
        est_usd: float,
        pool: Literal["normal", "report"],
        is_fallback: bool,
        day: date,
        now: datetime,
        ttl_s: float,
        budget: BudgetCfg,
    ) -> BudgetReservation:
        day_start, day_end = _cn_day_utc_bounds(day)
        expires_at = now + timedelta(seconds=ttl_s)
        pool_label = f"{pool}:fallback" if is_fallback else pool

        with self._sf() as session:
            try:
                session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:lk))"), {"lk": f"llm_cap:{day}"})

                # 1. run 级预算校验
                if run_id is not None and est_usd > 0:
                    spent = float(
                        session.execute(
                            text(
                                """
                                SELECT coalesce(sum(cost_usd), 0)
                                  FROM ap.llm_calls
                                 WHERE run_id = :rid AND NOT cache_hit
                                """
                            ),
                            {"rid": run_id},
                        ).scalar_one()
                    )
                    reserved = float(
                        session.execute(
                            text(
                                """
                                SELECT coalesce(sum(est_usd), 0)
                                  FROM ap.llm_reservations
                                 WHERE run_id = :rid AND expires_at > :now
                                """
                            ),
                            {"rid": run_id, "now": now},
                        ).scalar_one()
                    )
                    eff_limit = budget.run_usd - (budget.report_reserve_usd if pool == "normal" else 0.0)
                    if spent + reserved + est_usd > eff_limit + 1e-12:
                        raise LLMBudgetExceeded(
                            f"run LLM 预算不足：已花 ${spent:.4f} + 预留 ${reserved:.4f} "
                            f"+ 预估 ${est_usd:.4f} > 上限 ${eff_limit:.4f}",
                            details={"scope": "run", "spent": spent, "est": est_usd, "limit": eff_limit},
                        )
                    if is_fallback:
                        fb_spent = float(
                            session.execute(
                                text(
                                    """
                                    SELECT coalesce(sum(cost_usd), 0)
                                      FROM ap.llm_calls
                                     WHERE run_id = :rid AND NOT cache_hit
                                       AND cardinality(fallback_from) > 0
                                    """
                                ),
                                {"rid": run_id},
                            ).scalar_one()
                        )
                        fb_res = float(
                            session.execute(
                                text(
                                    """
                                    SELECT coalesce(sum(est_usd), 0)
                                      FROM ap.llm_reservations
                                     WHERE run_id = :rid AND pool LIKE '%:fallback' AND expires_at > :now
                                    """
                                ),
                                {"rid": run_id, "now": now},
                            ).scalar_one()
                        )
                        if fb_spent + fb_res + est_usd > budget.fallback_run_usd + 1e-12:
                            raise LLMBudgetExceeded(
                                f"run 回退 LLM 预算不足：已花 ${fb_spent:.4f} "
                                f"+ 预估 ${est_usd:.4f} > 上限 ${budget.fallback_run_usd:.4f}",
                                details={
                                    "scope": "fallback",
                                    "spent": fb_spent,
                                    "est": est_usd,
                                    "limit": budget.fallback_run_usd,
                                },
                            )

                # 2. 项目日预算校验
                if est_usd > 0:
                    day_spent = float(
                        session.execute(
                            text(
                                """
                                SELECT coalesce(sum(cost_usd), 0)
                                  FROM ap.llm_calls
                                 WHERE NOT cache_hit AND ts_start >= :d0 AND ts_start < :d1
                                """
                            ),
                            {"d0": day_start, "d1": day_end},
                        ).scalar_one()
                    )
                    day_res = float(
                        session.execute(
                            text(
                                """
                                SELECT coalesce(sum(est_usd), 0)
                                  FROM ap.llm_reservations
                                 WHERE day = :day AND expires_at > :now
                                """
                            ),
                            {"day": day, "now": now},
                        ).scalar_one()
                    )
                    if day_spent + day_res + est_usd > budget.daily_usd + 1e-12:
                        raise LLMBudgetExceeded(
                            f"项目每日 LLM 预算不足：已花 ${day_spent:.4f} "
                            f"+ 预估 ${est_usd:.4f} > 上限 ${budget.daily_usd:.4f}",
                            details={"scope": "daily", "spent": day_spent, "est": est_usd, "limit": budget.daily_usd},
                        )

                res_id = uuid.uuid4()
                session.execute(
                    text(
                        """
                        INSERT INTO ap.llm_reservations (id, run_id, day, est_usd, pool, expires_at)
                        VALUES (:id, :rid, :day, :est, :pool, :exp)
                        """
                    ),
                    {
                        "id": res_id,
                        "rid": run_id,
                        "day": day,
                        "est": Decimal(str(round(est_usd, 6))),
                        "pool": pool_label,
                        "exp": expires_at,
                    },
                )
                session.commit()
                return BudgetReservation(
                    reservation_id=str(res_id),
                    run_id=run_id,
                    day=day,
                    est_usd=est_usd,
                    is_fallback=is_fallback,
                    expires_at=expires_at,
                )
            except Exception:
                session.rollback()
                raise

    def release(self, reservation_id: str) -> None:
        with self._sf() as session:
            session.execute(
                text("DELETE FROM ap.llm_reservations WHERE id = :id"),
                {"id": uuid.UUID(reservation_id)},
            )
            session.commit()

    def record_call(self, rec: LLMCallRecord, *, reservation_id: str | None = None) -> int:
        try:
            lcid = uuid.UUID(rec.logical_call_id)
        except ValueError:
            lcid = uuid.uuid5(uuid.NAMESPACE_URL, rec.logical_call_id)

        eff_cost = Decimal("0") if rec.cache_hit else Decimal(str(round(rec.cost_usd, 6)))
        with self._sf() as session:
            if reservation_id is not None:
                session.execute(
                    text("DELETE FROM ap.llm_reservations WHERE id = :id"),
                    {"id": uuid.UUID(reservation_id)},
                )
            row = session.execute(
                text(
                    """
                    INSERT INTO ap.llm_calls (
                      logical_call_id, attempt, run_id, thread_id, node, role, step,
                      provider, model, model_version, mode, thinking, effort, endpoint,
                      input_tokens_cache_hit, input_tokens_cache_miss, output_tokens,
                      reasoning_tokens, cache_write_tokens, cost_usd, price_version,
                      peak, latency_ms, ts_start, ts_end, cache_hit, cache_key,
                      fallback_from, outcome, finish_reason, error_code, request_id
                    ) VALUES (
                      :lcid, :attempt, :rid, :tid, :node, :role, :step,
                      :provider, :model, :mver, :mode, :thinking, :effort, :endpoint,
                      :tok_hit, :tok_miss, :tok_out,
                      :tok_reason, :tok_write, :cost, :pver,
                      :peak, :lat, :ts0, :ts1, :chit, :ckey,
                      :fb, :outcome, :fr, :ecode, :req_id
                    )
                    RETURNING id
                    """
                ),
                {
                    "lcid": lcid,
                    "attempt": rec.attempt,
                    "rid": rec.run_id,
                    "tid": rec.run_id,
                    "node": rec.node,
                    "role": rec.role,
                    "step": rec.step,
                    "provider": rec.provider,
                    "model": rec.model,
                    "mver": rec.model_version,
                    "mode": rec.mode,
                    "thinking": rec.thinking,
                    "effort": rec.effort,
                    "endpoint": rec.endpoint,
                    "tok_hit": rec.usage.input_cache_hit,
                    "tok_miss": rec.usage.input_cache_miss,
                    "tok_out": rec.usage.output,
                    "tok_reason": rec.usage.reasoning,
                    "tok_write": rec.usage.cache_write,
                    "cost": eff_cost,
                    "pver": rec.price_version or PRICE_VERSION,
                    "peak": rec.peak,
                    "lat": rec.latency_ms,
                    "ts0": rec.ts_start,
                    "ts1": rec.ts_end,
                    "chit": rec.cache_hit,
                    "ckey": rec.cache_key if (rec.cache_key and len(rec.cache_key) == 64) else None,
                    "fb": list(rec.fallback_from),
                    "outcome": rec.outcome,
                    "fr": rec.finish_reason,
                    "ecode": rec.error_code,
                    "req_id": rec.request_id,
                },
            ).one()
            if rec.run_id is not None and not rec.cache_hit and eff_cost > 0:
                session.execute(
                    text(
                        """
                        UPDATE ap.research_runs
                           SET llm_cost_usd = llm_cost_usd + :cost, updated_at = now()
                         WHERE id = :rid
                        """
                    ),
                    {"cost": eff_cost, "rid": rec.run_id},
                )
            session.commit()
            return int(row[0])

    def run_spent(self, run_id: str) -> float:
        with self._sf() as session:
            val = session.execute(
                text("SELECT coalesce(sum(cost_usd), 0) FROM ap.llm_calls WHERE run_id = :rid AND NOT cache_hit"),
                {"rid": run_id},
            ).scalar_one()
            return round(float(val), 8)

    def daily_spent(self, day: date) -> float:
        d0, d1 = _cn_day_utc_bounds(day)
        with self._sf() as session:
            val = session.execute(
                text(
                    """
                    SELECT coalesce(sum(cost_usd), 0)
                      FROM ap.llm_calls
                     WHERE NOT cache_hit AND ts_start >= :d0 AND ts_start < :d1
                    """
                ),
                {"d0": d0, "d1": d1},
            ).scalar_one()
            return round(float(val), 8)

    def distinct_models(
        self,
        run_id: str,
        *,
        outcomes: tuple[str, ...] = ("ok", "repaired"),
    ) -> list[str]:
        with self._sf() as session:
            rows = (
                session.execute(
                    text(
                        """
                    SELECT DISTINCT model
                      FROM ap.llm_calls
                     WHERE run_id = :rid AND outcome = ANY(:outcomes)
                     ORDER BY model ASC
                    """
                    ),
                    {"rid": run_id, "outcomes": list(outcomes)},
                )
                .scalars()
                .all()
            )
            return [str(m) for m in rows]

    def list_calls(self, run_id: str | None = None) -> list[LLMCallRecord]:
        with self._sf() as session:
            if run_id is None:
                rows = session.execute(text("SELECT * FROM ap.llm_calls ORDER BY id ASC")).all()
            else:
                rows = session.execute(
                    text("SELECT * FROM ap.llm_calls WHERE run_id = :rid ORDER BY id ASC"),
                    {"rid": run_id},
                ).all()
            out: list[LLMCallRecord] = []
            for r in rows:
                outcome_val: CallOutcome = str(r.outcome)  # type: ignore[assignment]
                out.append(
                    LLMCallRecord(
                        call_id=int(r.id),
                        logical_call_id=str(r.logical_call_id),
                        attempt=int(r.attempt),
                        run_id=str(r.run_id) if r.run_id is not None else None,
                        node=str(r.node or ""),
                        role=str(r.role),
                        step=int(r.step or 0),
                        provider=str(r.provider),
                        model=str(r.model),
                        model_version=str(r.model_version) if r.model_version is not None else None,
                        mode=str(r.mode or ""),
                        thinking=bool(r.thinking),
                        effort=str(r.effort) if r.effort is not None else None,
                        endpoint=str(r.endpoint or ""),
                        usage=Usage(
                            input_cache_hit=int(r.input_tokens_cache_hit),
                            input_cache_miss=int(r.input_tokens_cache_miss),
                            output=int(r.output_tokens),
                            reasoning=int(r.reasoning_tokens),
                            cache_write=int(r.cache_write_tokens),
                        ),
                        cost_usd=float(r.cost_usd),
                        price_version=str(r.price_version),
                        peak=r.peak,
                        latency_ms=int(r.latency_ms or 0),
                        ts_start=r.ts_start,
                        ts_end=r.ts_end or r.ts_start,
                        cache_hit=bool(r.cache_hit),
                        cache_key=str(r.cache_key).strip() if r.cache_key is not None else None,
                        fallback_from=list(r.fallback_from or []),
                        outcome=outcome_val,
                        finish_reason=str(r.finish_reason or "stop"),
                        error_code=str(r.error_code) if r.error_code is not None else None,
                        request_id=str(r.request_id) if r.request_id is not None else None,
                    )
                )
            return out


class PgStores:
    """Postgres 版仓储包（与 InMemoryStores 接口对称，满足 agents.common.deps.StoresBundle）。"""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        clock: Clock | None = None,
        daily_trial_cap: int = 200,
        api_key_daily_cap: int = 60,
    ) -> None:
        self.session_factory = session_factory
        self.clock: Clock = clock if clock is not None else SystemClock()
        self.ledger = PgLedger(
            session_factory,
            daily_trial_cap=daily_trial_cap,
            api_key_daily_cap=api_key_daily_cap,
            clock=self.clock,
        )
        self.approvals = PgApprovalReader(session_factory, clock=self.clock)
        self.factors = PgFactorRepo(session_factory, clock=self.clock)
        self.backtests = PgBacktestRepo(session_factory)
        self.events = PgEventSink(session_factory)
        self.audit = PgAuditSink(session_factory)
        self.ops_store = PgOpsDataStore(session_factory)
        self.llm_accounting = PgAccountingStore(session_factory)
