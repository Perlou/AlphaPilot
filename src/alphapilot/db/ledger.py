"""Postgres 只追加试验账本（PgLedger，实现 tools.ledger.TrialLedger，data-model.md §4）。"""

from __future__ import annotations

import json
import math
import uuid
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal

import numpy as np
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from alphapilot.core.clock import CN_TZ, Clock, SystemClock
from alphapilot.tools.errors import BudgetExceeded, HoldoutViolation, ToolErrorCode
from alphapilot.tools.ledger import BudgetPool, Reservation, TrialRecord, TrialStatus, TrialWindow


def _cn_day_utc_bounds(day: date) -> tuple[datetime, datetime]:
    """将 Asia/Shanghai 自然日转换为 UTC 半开区间 [start, end)。"""
    start_cn = datetime.combine(day, time.min, tzinfo=CN_TZ)
    end_cn = start_cn + timedelta(days=1)
    return start_cn.astimezone(UTC), end_cn.astimezone(UTC)


def _finite_or_none(val: float | None) -> float | None:
    if val is None:
        return None
    f = float(val)
    return f if math.isfinite(f) else None


def _row_to_trial_record(row: Any) -> TrialRecord:
    metrics_raw = row.metrics if isinstance(row.metrics, dict) else {}
    return TrialRecord(
        trial_id=int(row.id),
        run_id=str(row.run_id) if row.run_id is not None else None,
        tool=str(row.tool),
        window=str(row.window),  # type: ignore[arg-type]
        canonical_hash=(str(row.canonical_hash).strip() if row.canonical_hash is not None else ""),
        expr=str(row.expr),
        snapshot_id=str(row.snapshot_id),
        split_id=str(row.split_id),
        horizon=int(row.horizon),
        sample_every=int(row.sample_every),
        status=str(row.status),  # type: ignore[arg-type]
        idempotency_key=str(row.idempotency_key),
        created_at=row.created_at,
        holdout_window_id=str(row.holdout_window_id) if row.holdout_window_id is not None else None,
        family=metrics_raw.get("family"),
        hypothesis_ref=None,
        metrics=dict(metrics_raw) if metrics_raw else None,
        error=str(row.error) if row.error is not None else None,
        p_value=float(row.p_value) if row.p_value is not None else None,
        icir=float(row.icir) if row.icir is not None else None,
        n_periods=int(row.n_periods) if row.n_periods is not None else 0,
        skew=float(row.skew) if row.skew is not None else 0.0,
        kurt=float(row.kurt) if row.kurt is not None else 3.0,
        evidence_level=str(row.evidence_level) if row.evidence_level is not None else None,
        contamination=str(row.contamination) if row.contamination is not None else None,
        extra={
            "approval_id": row.approval_id,
            "parent_trial_id": row.parent_trial_id,
            "actor": row.actor,
        },
    )


class PgLedger:
    """Postgres 版 TrialLedger：基于 trial_reservations、advisory lock 与只追加 trials 表。"""

    def __init__(
        self,
        session_factory: sessionmaker[Session],
        *,
        daily_trial_cap: int = 200,
        api_key_daily_cap: int = 60,
        reservation_ttl_s: float = 300.0,
        clock: Clock | None = None,
    ) -> None:
        self._sf = session_factory
        self._daily_trial_cap = daily_trial_cap
        self._api_key_daily_cap = api_key_daily_cap
        self._reservation_ttl_s = reservation_ttl_s
        self._clock: Clock = clock if clock is not None else SystemClock()

    def _effective_daily_cap(self, session: Session) -> int:
        row = session.execute(text("SELECT value FROM ap.app_settings WHERE key = 'guards.daily_trial_cap'")).first()
        if row is not None and isinstance(row[0], (int, float)):
            return int(row[0])
        return self._daily_trial_cap

    def reserve(
        self,
        run_id: str,
        n: int = 1,
        *,
        pool: BudgetPool = "explore",
        api_key_id: str | None = None,
        day: date | None = None,
    ) -> Reservation:
        if n <= 0:
            raise ValueError("预留数量 n 必须为正整数")
        eff_day = day if day is not None else self._clock.today_cn()
        day_start, day_end = _cn_day_utc_bounds(eff_day)
        now = self._clock.now_utc()
        expires_at = now + timedelta(seconds=self._reservation_ttl_s)
        key_id_int = int(api_key_id) if (api_key_id is not None and api_key_id.isdigit()) else None

        with self._sf() as session:
            try:
                # 1. 对当日日限额加事务级 advisory lock，消除并发 TOCTOU
                session.execute(text("SELECT pg_advisory_xact_lock(hashtext(:lk))"), {"lk": f"trial_cap:{eff_day}"})
                daily_cap = self._effective_daily_cap(session)
                day_total = int(
                    session.execute(
                        text(
                            """
                            SELECT
                              (SELECT count(*) FROM ap.trials
                                WHERE created_at >= :d0 AND created_at < :d1)
                            + (SELECT coalesce(sum(n), 0) FROM ap.trial_reservations
                                WHERE day = :day AND expires_at > :now)
                            """
                        ),
                        {"d0": day_start, "d1": day_end, "day": eff_day, "now": now},
                    ).scalar_one()
                )
                if day_total + n > daily_cap:
                    raise BudgetExceeded(
                        f"已达到项目每日 trial 上限（{day_total}/{daily_cap}）",
                        code=ToolErrorCode.BUDGET_DAILY,
                        details={"used": day_total, "cap": daily_cap},
                    )

                # 2. explore 池受 run.max_trials 与 api_key 日上限约束；post_gate 跳过 run.max_trials
                if pool == "explore":
                    row = session.execute(
                        text(
                            """
                            UPDATE ap.research_runs
                               SET trials_used = trials_used + :n, updated_at = now()
                             WHERE id = :run_id AND trials_used + :n <= max_trials
                            RETURNING trials_used, max_trials
                            """
                        ),
                        {"n": n, "run_id": run_id},
                    ).first()
                    if row is None:
                        cur = session.execute(
                            text("SELECT trials_used, max_trials FROM ap.research_runs WHERE id = :run_id"),
                            {"run_id": run_id},
                        ).first()
                        used = int(cur[0]) if cur is not None else 0
                        mx = int(cur[1]) if cur is not None else 0
                        raise BudgetExceeded(
                            f"已达到当前研究会话的 trial 预算上限（{used}/{mx}）",
                            code=ToolErrorCode.BUDGET_TRIALS,
                            details={"used": used, "max": mx},
                        )

                    if key_id_int is not None:
                        kcap_row = session.execute(
                            text("SELECT daily_trial_cap FROM ap.api_keys WHERE id = :kid"),
                            {"kid": key_id_int},
                        ).first()
                        key_cap = int(kcap_row[0]) if kcap_row is not None else self._api_key_daily_cap
                        key_used = int(
                            session.execute(
                                text(
                                    """
                                    SELECT
                                      (SELECT count(*) FROM ap.trials
                                        WHERE api_key_id = :kid AND created_at >= :d0 AND created_at < :d1)
                                    + (SELECT coalesce(sum(n), 0) FROM ap.trial_reservations
                                        WHERE api_key_id = :kid AND day = :day
                                          AND pool = 'explore' AND expires_at > :now)
                                    """
                                ),
                                {"kid": key_id_int, "d0": day_start, "d1": day_end, "day": eff_day, "now": now},
                            ).scalar_one()
                        )
                        if key_used + n > key_cap:
                            raise BudgetExceeded(
                                f"已达到 API key 每日 trial 上限（{key_used}/{key_cap}）",
                                code=ToolErrorCode.BUDGET_KEY,
                                details={"used": key_used, "cap": key_cap},
                            )

                res_id = uuid.uuid4()
                session.execute(
                    text(
                        """
                        INSERT INTO ap.trial_reservations (id, run_id, api_key_id, day, n, pool, expires_at)
                        VALUES (:id, :run_id, :api_key_id, :day, :n, :pool, :expires_at)
                        """
                    ),
                    {
                        "id": res_id,
                        "run_id": run_id,
                        "api_key_id": key_id_int,
                        "day": eff_day,
                        "n": n,
                        "pool": pool,
                        "expires_at": expires_at,
                    },
                )
                session.commit()
                return Reservation(
                    reservation_id=str(res_id),
                    run_id=run_id,
                    n=n,
                    pool=pool,
                    day=eff_day,
                    api_key_id=api_key_id,
                    created_at=now,
                )
            except Exception:
                session.rollback()
                raise

    def release(self, res: Reservation) -> None:
        """接触数据前失败时归还预留与 run 级计数。"""
        with self._sf() as session:
            try:
                deleted = session.execute(
                    text("DELETE FROM ap.trial_reservations WHERE id = :id RETURNING run_id, n, pool"),
                    {"id": uuid.UUID(res.reservation_id)},
                ).first()
                if deleted is not None and str(deleted[2]) == "explore":
                    session.execute(
                        text(
                            """
                            UPDATE ap.research_runs
                               SET trials_used = greatest(0, trials_used - :n), updated_at = now()
                             WHERE id = :run_id
                            """
                        ),
                        {"n": int(deleted[1]), "run_id": str(deleted[0])},
                    )
                session.commit()
            except Exception:
                session.rollback()
                raise

    def append(self, rec: TrialRecord, res: Reservation | None, idempotency_key: str) -> int:
        metrics = dict(rec.metrics) if rec.metrics is not None else {}
        if rec.family is not None:
            metrics.setdefault("family", rec.family)

        actor = str(rec.extra.get("actor") or "agent:coder")
        approval_id = rec.extra.get("approval_id")
        parent_trial_id = rec.extra.get("parent_trial_id")
        raw_key_id = rec.extra.get("api_key_id") or (res.api_key_id if res is not None else None)
        api_key_id = int(raw_key_id) if (raw_key_id is not None and str(raw_key_id).isdigit()) else None

        ev_level = rec.evidence_level or ("IS" if rec.window == "IS" else "PSEUDO_OOS")
        contamination = None if rec.window == "IS" else (rec.contamination or "unknown")
        db_pool = "post_gate" if (res is not None and res.pool == "post_gate") else "normal"

        # 标准化浮点指标（NaN/Inf 转 None）
        ic_val = _finite_or_none(metrics.get("ic_mean"))
        icir_val = _finite_or_none(rec.icir if rec.icir is not None else metrics.get("icir"))
        t_val = _finite_or_none(metrics.get("t") if "t" in metrics else metrics.get("t_stat"))
        p_val = _finite_or_none(rec.p_value)
        if p_val is not None:
            p_val = min(1.0, max(0.0, p_val))
        sr_val = icir_val if rec.tool == "factor.evaluate" else _finite_or_none(metrics.get("sharpe"))

        with self._sf() as session:
            try:
                # 1. 幂等键检查（复用已有行时释放预留）
                existing = session.execute(
                    text("SELECT id FROM ap.trials WHERE idempotency_key = :k"),
                    {"k": idempotency_key},
                ).first()
                if existing is not None:
                    if res is not None:
                        self._consume_reservation_in_tx(session, res, refund_explore=True)
                    session.commit()
                    return int(existing[0])

                # 2. 写入只追加 trials 表
                row = session.execute(
                    text(
                        """
                        INSERT INTO ap.trials (
                          run_id, actor, api_key_id, tool, "window", split_id, holdout_window_id,
                          approval_id, parent_trial_id, expr, canonical_expr, canonical_hash, canonical_version,
                          snapshot_id, horizon, sample_every, status, error,
                          ic, icir, t_stat, p_value, n_periods, ic_h1, ic_h2,
                          coverage, lookahead_ok, max_corr, max_corr_with, turnover, sr, skew, kurt,
                          metrics, evidence_level, contamination, pool, idempotency_key, created_at
                        ) VALUES (
                          :run_id, :actor, :api_key_id, :tool, CAST(:window AS ap.trial_window),
                          :split_id, :holdout_window_id,
                          :approval_id, :parent_trial_id, :expr, :canonical_expr, :canonical_hash, :canonical_version,
                          :snapshot_id, :horizon, :sample_every, CAST(:status AS ap.trial_status), :error,
                          :ic, :icir, :t_stat, :p_value, :n_periods, :ic_h1, :ic_h2,
                          :coverage, :lookahead_ok, :max_corr, :max_corr_with, :turnover, :sr, :skew, :kurt,
                          CAST(:metrics AS jsonb), CAST(:evidence_level AS ap.evidence_level),
                          :contamination, CAST(:pool AS ap.trial_pool), :idempotency_key, :created_at
                        )
                        ON CONFLICT (idempotency_key) DO NOTHING
                        RETURNING id
                        """
                    ),
                    {
                        "run_id": rec.run_id,
                        "actor": actor,
                        "api_key_id": api_key_id,
                        "tool": rec.tool,
                        "window": rec.window,
                        "split_id": rec.split_id,
                        "holdout_window_id": rec.holdout_window_id,
                        "approval_id": approval_id,
                        "parent_trial_id": parent_trial_id,
                        "expr": rec.expr[:400],
                        "canonical_expr": rec.expr[:400],
                        "canonical_hash": rec.canonical_hash if len(rec.canonical_hash) == 64 else None,
                        "canonical_version": 1,
                        "snapshot_id": rec.snapshot_id,
                        "horizon": rec.horizon,
                        "sample_every": rec.sample_every,
                        "status": rec.status,
                        "error": rec.error,
                        "ic": ic_val,
                        "icir": icir_val,
                        "t_stat": t_val,
                        "p_value": p_val,
                        "n_periods": rec.n_periods,
                        "ic_h1": _finite_or_none(metrics.get("ic_h1")),
                        "ic_h2": _finite_or_none(metrics.get("ic_h2")),
                        "coverage": _finite_or_none(metrics.get("coverage")),
                        "lookahead_ok": metrics.get("lookahead_ok"),
                        "max_corr": _finite_or_none(metrics.get("max_corr")),
                        "max_corr_with": metrics.get("max_corr_with"),
                        "turnover": _finite_or_none(metrics.get("turnover")),
                        "sr": sr_val,
                        "skew": _finite_or_none(rec.skew),
                        "kurt": _finite_or_none(rec.kurt),
                        "metrics": json.dumps(metrics, ensure_ascii=False, default=str),
                        "evidence_level": ev_level,
                        "contamination": contamination,
                        "pool": db_pool,
                        "idempotency_key": idempotency_key,
                        "created_at": rec.created_at,
                    },
                ).first()

                if row is None:
                    # 并发命中同一幂等键
                    ex2 = session.execute(
                        text("SELECT id FROM ap.trials WHERE idempotency_key = :k"),
                        {"k": idempotency_key},
                    ).one()
                    if res is not None:
                        self._consume_reservation_in_tx(session, res, refund_explore=True)
                    session.commit()
                    return int(ex2[0])

                if res is not None:
                    self._consume_reservation_in_tx(session, res, refund_explore=False)
                session.commit()
                return int(row[0])
            except IntegrityError as exc:
                session.rollback()
                msg = str(exc.orig or exc)
                if "trials_holdout_once" in msg:
                    if res is not None:
                        self.release(res)
                    raise HoldoutViolation(
                        "该表达式在当前 holdout 窗口已经评估过（holdout 只能使用一次）",
                        code=ToolErrorCode.HOLDOUT_REUSED,
                        details={"canonical_hash": rec.canonical_hash},
                    ) from exc
                raise
            except Exception:
                session.rollback()
                raise

    @staticmethod
    def _consume_reservation_in_tx(session: Session, res: Reservation, *, refund_explore: bool) -> None:
        deleted = session.execute(
            text("DELETE FROM ap.trial_reservations WHERE id = :id RETURNING run_id, n, pool"),
            {"id": uuid.UUID(res.reservation_id)},
        ).first()
        if refund_explore and deleted is not None and str(deleted[2]) == "explore":
            session.execute(
                text(
                    """
                    UPDATE ap.research_runs
                       SET trials_used = greatest(0, trials_used - :n), updated_at = now()
                     WHERE id = :run_id
                    """
                ),
                {"n": int(deleted[1]), "run_id": str(deleted[0])},
            )

    def find(
        self,
        *,
        canonical_hash: str,
        snapshot_id: str,
        split_id: str,
        horizon: int,
        sample_every: int,
        window: str = "IS",
    ) -> TrialRecord | None:
        with self._sf() as session:
            row = session.execute(
                text(
                    """
                    SELECT * FROM ap.trials
                     WHERE tool = 'factor.evaluate'
                       AND "window" = CAST(:window AS ap.trial_window)
                       AND canonical_hash = :chash
                       AND snapshot_id = :snap
                       AND split_id = :split
                       AND horizon = :h
                       AND sample_every = :se
                     ORDER BY id ASC
                     LIMIT 1
                    """
                ),
                {
                    "window": window,
                    "chash": canonical_hash,
                    "snap": snapshot_id,
                    "split": split_id,
                    "h": horizon,
                    "se": sample_every,
                },
            ).first()
            return _row_to_trial_record(row) if row is not None else None

    def find_by_idempotency_key(self, idempotency_key: str) -> TrialRecord | None:
        with self._sf() as session:
            row = session.execute(
                text("SELECT * FROM ap.trials WHERE idempotency_key = :k LIMIT 1"),
                {"k": idempotency_key},
            ).first()
            return _row_to_trial_record(row) if row is not None else None

    def get(self, trial_id: int) -> TrialRecord | None:
        with self._sf() as session:
            row = session.execute(
                text("SELECT * FROM ap.trials WHERE id = :id"),
                {"id": trial_id},
            ).first()
            return _row_to_trial_record(row) if row is not None else None

    def list_is_trials(
        self,
        *,
        run_id: str | None = None,
        canonical_hash: str | None = None,
        family: str | None = None,
        status: Literal["ok", "error", "all"] = "ok",
    ) -> list[TrialRecord]:
        with self._sf() as session:
            rows = session.execute(
                text(
                    """
                    SELECT * FROM ap.trials
                     WHERE "window" = 'IS'
                       AND tool = 'factor.evaluate'
                       AND (CAST(:run_id AS text) IS NULL OR run_id = :run_id)
                       AND (CAST(:chash AS text) IS NULL OR canonical_hash = :chash)
                       AND (CAST(:status AS text) IS NULL OR status = CAST(:status AS ap.trial_status))
                     ORDER BY id ASC
                    """
                ),
                {
                    "run_id": run_id,
                    "chash": canonical_hash,
                    "status": None if status == "all" else status,
                },
            ).all()
            out = [_row_to_trial_record(r) for r in rows]
            if family is not None:
                out = [r for r in out if r.family == family]
            return out

    def count(self, *, window: str = "IS", upto: int | None = None) -> int:
        with self._sf() as session:
            if upto is None:
                val = session.execute(
                    text('SELECT count(*) FROM ap.trials WHERE "window" = CAST(:w AS ap.trial_window)'),
                    {"w": window},
                ).scalar_one()
            else:
                val = session.execute(
                    text('SELECT count(*) FROM ap.trials WHERE "window" = CAST(:w AS ap.trial_window) AND id <= :upto'),
                    {"w": window, "upto": upto},
                ).scalar_one()
            return int(val)

    def pvalues(self, *, window: str = "IS", upto: int) -> np.ndarray:
        with self._sf() as session:
            rows = (
                session.execute(
                    text(
                        """
                    SELECT coalesce(p_value, 1.0)
                      FROM ap.trials
                     WHERE "window" = CAST(:w AS ap.trial_window) AND id <= :upto
                     ORDER BY id ASC
                    """
                    ),
                    {"w": window, "upto": upto},
                )
                .scalars()
                .all()
            )
            return np.asarray([float(v) for v in rows], dtype=float)

    def icirs(self, *, window: str = "IS", upto: int) -> np.ndarray:
        with self._sf() as session:
            rows = (
                session.execute(
                    text(
                        """
                    SELECT icir
                      FROM ap.trials
                     WHERE "window" = CAST(:w AS ap.trial_window)
                       AND tool = 'factor.evaluate'
                       AND status = 'ok'
                       AND id <= :upto
                       AND icir IS NOT NULL
                     ORDER BY id ASC
                    """
                    ),
                    {"w": window, "upto": upto},
                )
                .scalars()
                .all()
            )
            return np.asarray([float(v) for v in rows if math.isfinite(float(v))], dtype=float)

    def trial_moments(self, trial_ids: Sequence[int]) -> dict[int, tuple[int, float, float]]:
        if not trial_ids:
            return {}
        with self._sf() as session:
            rows = session.execute(
                text(
                    """
                    SELECT id, coalesce(n_periods, 0), coalesce(skew, 0.0), coalesce(kurt, 3.0)
                      FROM ap.trials
                     WHERE id = ANY(:ids)
                    """
                ),
                {"ids": list(trial_ids)},
            ).all()
            return {int(r[0]): (int(r[1]), float(r[2]), float(r[3])) for r in rows}

    def is_trial_maps(
        self,
        *,
        upto: int,
    ) -> tuple[dict[int, float], dict[int, float], dict[int, int], dict[int, float], dict[int, float]]:
        p_map: dict[int, float] = {}
        sr_map: dict[int, float] = {}
        n_map: dict[int, int] = {}
        skew_map: dict[int, float] = {}
        kurt_map: dict[int, float] = {}
        with self._sf() as session:
            rows = session.execute(
                text(
                    """
                    SELECT id, tool, status, p_value, icir, n_periods, skew, kurt
                      FROM ap.trials
                     WHERE "window" = 'IS' AND id <= :upto
                     ORDER BY id ASC
                    """
                ),
                {"upto": upto},
            ).all()
            for r in rows:
                tid = int(r[0])
                p_raw = r[3]
                p_map[tid] = 1.0 if p_raw is None or not math.isfinite(float(p_raw)) else float(p_raw)
                n_map[tid] = int(r[5]) if r[5] is not None else 0
                skew_map[tid] = float(r[6]) if r[6] is not None else 0.0
                kurt_map[tid] = float(r[7]) if r[7] is not None else 3.0
                if str(r[1]) == "factor.evaluate" and str(r[2]) == "ok" and r[4] is not None:
                    icir_f = float(r[4])
                    if math.isfinite(icir_f):
                        sr_map[tid] = icir_f
        return p_map, sr_map, n_map, skew_map, kurt_map

    def watermark(self) -> int:
        with self._sf() as session:
            val = session.execute(text("SELECT coalesce(max(id), 0) FROM ap.trials")).scalar_one()
            return int(val)

    def holdout_records(self, holdout_window_id: str, *, tool: str | None = None) -> list[TrialRecord]:
        with self._sf() as session:
            if tool is None:
                rows = session.execute(
                    text(
                        """
                        SELECT * FROM ap.trials
                         WHERE "window" = 'HOLDOUT' AND holdout_window_id = :hw
                         ORDER BY id ASC
                        """
                    ),
                    {"hw": holdout_window_id},
                ).all()
            else:
                rows = session.execute(
                    text(
                        """
                        SELECT * FROM ap.trials
                         WHERE "window" = 'HOLDOUT' AND holdout_window_id = :hw AND tool = :tool
                         ORDER BY id ASC
                        """
                    ),
                    {"hw": holdout_window_id, "tool": tool},
                ).all()
            return [_row_to_trial_record(r) for r in rows]

    def run_holdout_count(self, run_id: str) -> int:
        with self._sf() as session:
            val = session.execute(
                text(
                    """
                    SELECT count(*) FROM ap.trials
                     WHERE "window" = 'HOLDOUT' AND tool = 'holdout.evaluate' AND run_id = :run_id
                    """
                ),
                {"run_id": run_id},
            ).scalar_one()
            return int(val)

    def run_usage(self, run_id: str) -> tuple[int, int]:
        with self._sf() as session:
            row = session.execute(
                text("SELECT trials_used, max_trials FROM ap.research_runs WHERE id = :run_id"),
                {"run_id": run_id},
            ).first()
            if row is None:
                return 0, 30
            return int(row[0]), int(row[1])


__all__ = ["PgLedger", "TrialStatus", "TrialWindow"]
