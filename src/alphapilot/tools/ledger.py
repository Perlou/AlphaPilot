"""TrialLedger 协议与内存实现（tools-and-mcp.md §2.2、G2/G3 护栏）。"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Protocol

import numpy as np

from alphapilot.core.clock import CN_TZ, Clock, SystemClock
from alphapilot.tools.errors import BudgetExceeded, HoldoutViolation, ToolErrorCode

TrialWindow = Literal["IS", "HOLDOUT", "RESERVED"]
TrialStatus = Literal["ok", "error"]
BudgetPool = Literal["explore", "post_gate"]


@dataclass(frozen=True)
class Reservation:
    """一次原子预算预留凭证（成功写入后消耗，接触数据前失败可归还）。"""

    reservation_id: str
    run_id: str
    n: int
    pool: BudgetPool
    day: date
    api_key_id: str | None = None
    created_at: datetime | None = None


@dataclass(frozen=True)
class TrialRecord:
    """只追加的试验记录（写入后不可修改或删除）。"""

    trial_id: int
    run_id: str | None
    tool: str
    window: TrialWindow
    canonical_hash: str
    expr: str
    snapshot_id: str
    split_id: str
    horizon: int
    sample_every: int
    status: TrialStatus
    idempotency_key: str
    created_at: datetime
    holdout_window_id: str | None = None
    family: str | None = None
    hypothesis_ref: str | None = None
    metrics: dict[str, Any] | None = None
    error: str | None = None
    p_value: float | None = None
    icir: float | None = None
    n_periods: int = 0
    skew: float = 0.0
    kurt: float = 3.0
    evidence_level: str | None = None
    contamination: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


class TrialLedger(Protocol):
    """全局试验账本接口（M2 内存实现，M4 Postgres 实现）。"""

    def reserve(
        self,
        run_id: str,
        n: int = 1,
        *,
        pool: BudgetPool = "explore",
        api_key_id: str | None = None,
        day: date | None = None,
    ) -> Reservation: ...

    def append(self, rec: TrialRecord, res: Reservation | None, idempotency_key: str) -> int: ...

    def release(self, res: Reservation) -> None: ...

    def find(
        self,
        *,
        canonical_hash: str,
        snapshot_id: str,
        split_id: str,
        horizon: int,
        sample_every: int,
        window: str = "IS",
    ) -> TrialRecord | None: ...

    def find_by_idempotency_key(self, idempotency_key: str) -> TrialRecord | None: ...

    def get(self, trial_id: int) -> TrialRecord | None: ...

    def list_is_trials(
        self,
        *,
        run_id: str | None = None,
        canonical_hash: str | None = None,
        family: str | None = None,
        status: Literal["ok", "error", "all"] = "ok",
    ) -> list[TrialRecord]: ...

    def count(self, *, window: str = "IS", upto: int | None = None) -> int: ...

    def pvalues(self, *, window: str = "IS", upto: int) -> np.ndarray: ...

    def icirs(self, *, window: str = "IS", upto: int) -> np.ndarray: ...

    def trial_moments(self, trial_ids: Sequence[int]) -> dict[int, tuple[int, float, float]]: ...

    def is_trial_maps(
        self,
        *,
        upto: int,
    ) -> tuple[dict[int, float], dict[int, float], dict[int, int], dict[int, float], dict[int, float]]: ...

    def watermark(self) -> int: ...

    def holdout_records(self, holdout_window_id: str, *, tool: str | None = None) -> list[TrialRecord]: ...

    def run_holdout_count(self, run_id: str) -> int: ...

    def run_usage(self, run_id: str) -> tuple[int, int]: ...


class InMemoryLedger:
    """线程安全的内存只追加账本（支持 run / 项目日 / API key 三层上限与 post_gate 池）。"""

    def __init__(
        self,
        *,
        default_run_max_trials: int = 30,
        daily_trial_cap: int = 200,
        api_key_daily_cap: int = 60,
        clock: Clock | None = None,
    ) -> None:
        self._lock = threading.RLock()
        self._clock: Clock = clock if clock is not None else SystemClock()
        self._default_run_max_trials = default_run_max_trials
        self._daily_trial_cap = daily_trial_cap
        self._api_key_daily_cap = api_key_daily_cap

        self._records: list[TrialRecord] = []
        self._by_id: dict[int, TrialRecord] = {}
        self._by_idem: dict[str, TrialRecord] = {}
        self._holdout_once: set[tuple[str, str]] = set()  # (holdout_window_id, canonical_hash)

        self._run_limits: dict[str, int] = {}
        self._run_used: dict[str, int] = {}
        self._daily_used: dict[date, int] = {}
        self._key_daily_used: dict[tuple[str, date], int] = {}
        self._active_reservations: dict[str, Reservation] = {}
        self._hypothesis_trials: list[tuple[str, int, bool]] = []

    def configure_run(self, run_id: str, *, max_trials: int) -> None:
        with self._lock:
            self._run_limits[run_id] = max_trials

    def record_hypothesis_link(self, hypothesis_ref: str, trial_id: int, *, reused: bool) -> None:
        with self._lock:
            self._hypothesis_trials.append((hypothesis_ref, trial_id, reused))

    @property
    def hypothesis_links(self) -> list[tuple[str, int, bool]]:
        with self._lock:
            return list(self._hypothesis_trials)

    def _active_counts(self, run_id: str, day: date, api_key_id: str | None) -> tuple[int, int, int]:
        run_res = sum(r.n for r in self._active_reservations.values() if r.run_id == run_id and r.pool == "explore")
        day_res = sum(r.n for r in self._active_reservations.values() if r.day == day)
        key_res = (
            sum(
                r.n
                for r in self._active_reservations.values()
                if r.api_key_id == api_key_id and r.day == day and r.pool == "explore"
            )
            if api_key_id is not None
            else 0
        )
        return run_res, day_res, key_res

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
        with self._lock:
            eff_day = day if day is not None else self._clock.today_cn()
            run_res, day_res, key_res = self._active_counts(run_id, eff_day, api_key_id)

            # 1. 项目每日总上限（explore 与 post_gate 均计入）
            day_total = self._daily_used.get(eff_day, 0) + day_res
            if day_total + n > self._daily_trial_cap:
                raise BudgetExceeded(
                    f"已达到项目每日 trial 上限（{day_total}/{self._daily_trial_cap}）",
                    code=ToolErrorCode.BUDGET_DAILY,
                    details={"used": day_total, "cap": self._daily_trial_cap},
                )

            # 2. explore 池受 run 级与 API key 日上限约束；post_gate 不受 run.max_trials 约束
            if pool == "explore":
                run_limit = self._run_limits.get(run_id, self._default_run_max_trials)
                run_total = self._run_used.get(run_id, 0) + run_res
                if run_total + n > run_limit:
                    raise BudgetExceeded(
                        f"已达到当前研究会话的 trial 预算上限（{run_total}/{run_limit}）",
                        code=ToolErrorCode.BUDGET_TRIALS,
                        details={"used": run_total, "max": run_limit},
                    )
                if api_key_id is not None:
                    key_total = self._key_daily_used.get((api_key_id, eff_day), 0) + key_res
                    if key_total + n > self._api_key_daily_cap:
                        raise BudgetExceeded(
                            f"已达到 API key 每日 trial 上限（{key_total}/{self._api_key_daily_cap}）",
                            code=ToolErrorCode.BUDGET_KEY,
                            details={"used": key_total, "cap": self._api_key_daily_cap},
                        )

            res = Reservation(
                reservation_id=f"res_{uuid.uuid4().hex[:16]}",
                run_id=run_id,
                n=n,
                pool=pool,
                day=eff_day,
                api_key_id=api_key_id,
                created_at=self._clock.now_utc(),
            )
            self._active_reservations[res.reservation_id] = res
            return res

    def release(self, res: Reservation) -> None:
        with self._lock:
            self._active_reservations.pop(res.reservation_id, None)

    def append(self, rec: TrialRecord, res: Reservation | None, idempotency_key: str) -> int:
        with self._lock:
            # 1. 幂等键直接复用
            existing = self._by_idem.get(idempotency_key)
            if existing is not None:
                if res is not None:
                    self._active_reservations.pop(res.reservation_id, None)
                return existing.trial_id

            # 2. trials_holdout_once 唯一约束（仅约束 window='HOLDOUT' 且 tool='holdout.evaluate'）
            if rec.window == "HOLDOUT" and rec.tool == "holdout.evaluate":
                if not rec.holdout_window_id:
                    raise HoldoutViolation(
                        "HOLDOUT trial 缺少 holdout_window_id",
                        code=ToolErrorCode.HOLDOUT_NO_APPROVAL,
                    )
                ho_key = (rec.holdout_window_id, rec.canonical_hash)
                if ho_key in self._holdout_once:
                    if res is not None:
                        self._active_reservations.pop(res.reservation_id, None)
                    raise HoldoutViolation(
                        "该表达式在当前 holdout 窗口已经评估过（holdout 只能使用一次）",
                        code=ToolErrorCode.HOLDOUT_REUSED,
                        details={"canonical_hash": rec.canonical_hash},
                    )
                self._holdout_once.add(ho_key)

            trial_id = len(self._records) + 1
            stored = TrialRecord(
                trial_id=trial_id,
                run_id=rec.run_id,
                tool=rec.tool,
                window=rec.window,
                canonical_hash=rec.canonical_hash,
                expr=rec.expr,
                snapshot_id=rec.snapshot_id,
                split_id=rec.split_id,
                horizon=rec.horizon,
                sample_every=rec.sample_every,
                status=rec.status,
                idempotency_key=idempotency_key,
                created_at=rec.created_at,
                holdout_window_id=rec.holdout_window_id,
                family=rec.family,
                hypothesis_ref=rec.hypothesis_ref,
                metrics=dict(rec.metrics) if rec.metrics is not None else None,
                error=rec.error,
                p_value=rec.p_value,
                icir=rec.icir,
                n_periods=rec.n_periods,
                skew=rec.skew,
                kurt=rec.kurt,
                evidence_level=rec.evidence_level,
                contamination=rec.contamination,
                extra=dict(rec.extra),
            )
            self._records.append(stored)
            self._by_id[trial_id] = stored
            self._by_idem[idempotency_key] = stored

            # 消耗对应预留并记账
            eff_day = res.day if res is not None else stored.created_at.astimezone(CN_TZ).date()
            pool: BudgetPool = res.pool if res is not None else "explore"
            api_key_id = res.api_key_id if res is not None else None
            if res is not None:
                self._active_reservations.pop(res.reservation_id, None)

            self._daily_used[eff_day] = self._daily_used.get(eff_day, 0) + 1
            if pool == "explore":
                if stored.run_id is not None:
                    self._run_used[stored.run_id] = self._run_used.get(stored.run_id, 0) + 1
                if api_key_id is not None:
                    key_pair = (api_key_id, eff_day)
                    self._key_daily_used[key_pair] = self._key_daily_used.get(key_pair, 0) + 1

            return trial_id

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
        with self._lock:
            for rec in self._records:
                if (
                    rec.tool == "factor.evaluate"
                    and rec.window == window
                    and rec.canonical_hash == canonical_hash
                    and rec.snapshot_id == snapshot_id
                    and rec.split_id == split_id
                    and rec.horizon == horizon
                    and rec.sample_every == sample_every
                ):
                    return rec
            return None

    def find_by_idempotency_key(self, idempotency_key: str) -> TrialRecord | None:
        with self._lock:
            return self._by_idem.get(idempotency_key)

    def get(self, trial_id: int) -> TrialRecord | None:
        with self._lock:
            return self._by_id.get(trial_id)

    def list_is_trials(
        self,
        *,
        run_id: str | None = None,
        canonical_hash: str | None = None,
        family: str | None = None,
        status: Literal["ok", "error", "all"] = "ok",
    ) -> list[TrialRecord]:
        with self._lock:
            out: list[TrialRecord] = []
            for rec in self._records:
                if rec.window != "IS" or rec.tool != "factor.evaluate":
                    continue
                if run_id is not None and rec.run_id != run_id:
                    continue
                if canonical_hash is not None and rec.canonical_hash != canonical_hash:
                    continue
                if family is not None and rec.family != family:
                    continue
                if status not in ("all", rec.status):
                    continue
                out.append(rec)
            return out

    def count(self, *, window: str = "IS", upto: int | None = None) -> int:
        with self._lock:
            limit = upto if upto is not None else len(self._records)
            return sum(1 for rec in self._records if rec.window == window and rec.trial_id <= limit)

    def pvalues(self, *, window: str = "IS", upto: int) -> np.ndarray:
        with self._lock:
            vals = [
                1.0 if rec.p_value is None or not np.isfinite(rec.p_value) else float(rec.p_value)
                for rec in self._records
                if rec.window == window and rec.trial_id <= upto
            ]
            return np.asarray(vals, dtype=float)

    def icirs(self, *, window: str = "IS", upto: int) -> np.ndarray:
        with self._lock:
            vals = [
                float(rec.icir)
                for rec in self._records
                if rec.window == window
                and rec.tool == "factor.evaluate"
                and rec.status == "ok"
                and rec.trial_id <= upto
                and rec.icir is not None
                and np.isfinite(rec.icir)
            ]
            return np.asarray(vals, dtype=float)

    def trial_moments(self, trial_ids: Sequence[int]) -> dict[int, tuple[int, float, float]]:
        with self._lock:
            out: dict[int, tuple[int, float, float]] = {}
            for tid in trial_ids:
                rec = self._by_id.get(tid)
                if rec is not None:
                    out[tid] = (rec.n_periods, rec.skew, rec.kurt)
            return out

    def is_trial_maps(
        self,
        *,
        upto: int,
    ) -> tuple[dict[int, float], dict[int, float], dict[int, int], dict[int, float], dict[int, float]]:
        with self._lock:
            p_map: dict[int, float] = {}
            sr_map: dict[int, float] = {}
            n_map: dict[int, int] = {}
            skew_map: dict[int, float] = {}
            kurt_map: dict[int, float] = {}
            for rec in self._records:
                if rec.window != "IS" or rec.trial_id > upto:
                    continue
                p_val = 1.0 if rec.p_value is None or not np.isfinite(rec.p_value) else float(rec.p_value)
                p_map[rec.trial_id] = p_val
                n_map[rec.trial_id] = rec.n_periods
                skew_map[rec.trial_id] = rec.skew
                kurt_map[rec.trial_id] = rec.kurt
                if (
                    rec.tool == "factor.evaluate"
                    and rec.status == "ok"
                    and rec.icir is not None
                    and np.isfinite(rec.icir)
                ):
                    sr_map[rec.trial_id] = float(rec.icir)
            return p_map, sr_map, n_map, skew_map, kurt_map

    def watermark(self) -> int:
        with self._lock:
            return len(self._records)

    def holdout_records(self, holdout_window_id: str, *, tool: str | None = None) -> list[TrialRecord]:
        with self._lock:
            return [
                rec
                for rec in self._records
                if rec.window == "HOLDOUT"
                and rec.holdout_window_id == holdout_window_id
                and (tool is None or rec.tool == tool)
            ]

    def run_holdout_count(self, run_id: str) -> int:
        with self._lock:
            return sum(
                1
                for rec in self._records
                if rec.window == "HOLDOUT" and rec.tool == "holdout.evaluate" and rec.run_id == run_id
            )

    def run_usage(self, run_id: str) -> tuple[int, int]:
        with self._lock:
            run_res = sum(r.n for r in self._active_reservations.values() if r.run_id == run_id and r.pool == "explore")
            used = self._run_used.get(run_id, 0) + run_res
            limit = self._run_limits.get(run_id, self._default_run_max_trials)
            return used, limit
