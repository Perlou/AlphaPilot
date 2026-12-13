"""LLM 计费账本、预留与预算控制（llm-router.md §9.2 & §9.3）。"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Literal, Protocol

from alphapilot.core.clock import CN_TZ, Clock, SystemClock
from alphapilot.core.events import CoreEventSink
from alphapilot.llm.config import BudgetCfg
from alphapilot.llm.errors import LLMBudgetExceeded
from alphapilot.llm.prices import PRICE_VERSION
from alphapilot.llm.types import Usage

CallOutcome = Literal[
    "ok",
    "empty",
    "invalid",
    "repaired",
    "refusal",
    "length",
    "timeout",
    "rate_limited",
    "server_error",
    "bad_request",
]


@dataclass(frozen=True)
class BudgetReservation:
    reservation_id: str
    run_id: str | None
    day: date
    est_usd: float
    is_fallback: bool
    expires_at: datetime


@dataclass(frozen=True)
class LLMCallRecord:
    """单次 HTTP 请求或缓存命中对应的 llm_calls 账本记录。"""

    call_id: int
    logical_call_id: str
    attempt: int
    run_id: str | None
    node: str
    role: str
    step: int
    provider: str
    model: str
    model_version: str | None
    mode: str
    thinking: bool
    effort: str | None
    endpoint: str
    usage: Usage
    cost_usd: float
    price_version: str
    peak: bool | None
    latency_ms: int
    ts_start: datetime
    ts_end: datetime
    cache_hit: bool
    cache_key: str | None
    fallback_from: list[str] = field(default_factory=list)
    outcome: CallOutcome = "ok"
    finish_reason: str = "stop"
    error_code: str | None = None
    request_id: str | None = None


class AccountingStore(Protocol):
    """LLM 计费与预留存储端口（M3 内存实现，M4 Postgres 实现）。"""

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
    ) -> BudgetReservation: ...

    def release(self, reservation_id: str) -> None: ...

    def record_call(self, rec: LLMCallRecord, *, reservation_id: str | None = None) -> int: ...

    def run_spent(self, run_id: str) -> float: ...

    def daily_spent(self, day: date) -> float: ...

    def distinct_models(
        self,
        run_id: str,
        *,
        outcomes: tuple[str, ...] = ("ok", "repaired"),
    ) -> list[str]: ...

    def list_calls(self, run_id: str | None = None) -> list[LLMCallRecord]: ...


class InMemoryAccountingStore:
    """线程安全的内存版 LLM 计费账本。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._calls: list[LLMCallRecord] = []
        self._reservations: dict[str, BudgetReservation] = {}

    def _prune_expired(self, now: datetime) -> None:
        expired = [rid for rid, r in self._reservations.items() if r.expires_at <= now]
        for rid in expired:
            self._reservations.pop(rid, None)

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
        with self._lock:
            self._prune_expired(now)

            # 1. run 级额度（normal 池扣除 report_reserve_usd）
            if run_id is not None:
                spent = sum(c.cost_usd for c in self._calls if c.run_id == run_id and not c.cache_hit)
                reserved = sum(r.est_usd for r in self._reservations.values() if r.run_id == run_id)
                eff_limit = budget.run_usd - (budget.report_reserve_usd if pool == "normal" else 0.0)
                if est_usd > 0 and spent + reserved + est_usd > eff_limit + 1e-12:
                    raise LLMBudgetExceeded(
                        f"run LLM 预算不足：已花 ${spent:.4f} + 预留 ${reserved:.4f} "
                        f"+ 预估 ${est_usd:.4f} > 上限 ${eff_limit:.4f}",
                        details={"scope": "run", "spent": spent, "est": est_usd, "limit": eff_limit},
                    )
                if is_fallback:
                    fb_spent = sum(
                        c.cost_usd for c in self._calls if c.run_id == run_id and not c.cache_hit and c.fallback_from
                    )
                    fb_res = sum(r.est_usd for r in self._reservations.values() if r.run_id == run_id and r.is_fallback)
                    if est_usd > 0 and fb_spent + fb_res + est_usd > budget.fallback_run_usd + 1e-12:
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

            # 2. 项目日额度（跨所有 provider 与 run）
            day_spent = sum(
                c.cost_usd for c in self._calls if not c.cache_hit and c.ts_start.astimezone(CN_TZ).date() == day
            )
            day_res = sum(r.est_usd for r in self._reservations.values() if r.day == day)
            if est_usd > 0 and day_spent + day_res + est_usd > budget.daily_usd + 1e-12:
                raise LLMBudgetExceeded(
                    f"项目每日 LLM 预算不足：已花 ${day_spent:.4f} "
                    f"+ 预估 ${est_usd:.4f} > 上限 ${budget.daily_usd:.4f}",
                    details={"scope": "daily", "spent": day_spent, "est": est_usd, "limit": budget.daily_usd},
                )

            res = BudgetReservation(
                reservation_id=f"llmres_{uuid.uuid4().hex[:16]}",
                run_id=run_id,
                day=day,
                est_usd=est_usd,
                is_fallback=is_fallback,
                expires_at=now + timedelta(seconds=ttl_s),
            )
            self._reservations[res.reservation_id] = res
            return res

    def release(self, reservation_id: str) -> None:
        with self._lock:
            self._reservations.pop(reservation_id, None)

    def record_call(self, rec: LLMCallRecord, *, reservation_id: str | None = None) -> int:
        with self._lock:
            if reservation_id is not None:
                self._reservations.pop(reservation_id, None)
            call_id = len(self._calls) + 1
            stored = LLMCallRecord(
                call_id=call_id,
                logical_call_id=rec.logical_call_id,
                attempt=rec.attempt,
                run_id=rec.run_id,
                node=rec.node,
                role=rec.role,
                step=rec.step,
                provider=rec.provider,
                model=rec.model,
                model_version=rec.model_version,
                mode=rec.mode,
                thinking=rec.thinking,
                effort=rec.effort,
                endpoint=rec.endpoint,
                usage=rec.usage,
                cost_usd=rec.cost_usd,
                price_version=rec.price_version or PRICE_VERSION,
                peak=rec.peak,
                latency_ms=rec.latency_ms,
                ts_start=rec.ts_start,
                ts_end=rec.ts_end,
                cache_hit=rec.cache_hit,
                cache_key=rec.cache_key,
                fallback_from=list(rec.fallback_from),
                outcome=rec.outcome,
                finish_reason=rec.finish_reason,
                error_code=rec.error_code,
                request_id=rec.request_id,
            )
            self._calls.append(stored)
            return call_id

    def run_spent(self, run_id: str) -> float:
        with self._lock:
            return round(sum(c.cost_usd for c in self._calls if c.run_id == run_id and not c.cache_hit), 8)

    def daily_spent(self, day: date) -> float:
        with self._lock:
            return round(
                sum(c.cost_usd for c in self._calls if not c.cache_hit and c.ts_start.astimezone(CN_TZ).date() == day),
                8,
            )

    def distinct_models(
        self,
        run_id: str,
        *,
        outcomes: tuple[str, ...] = ("ok", "repaired"),
    ) -> list[str]:
        with self._lock:
            seen: list[str] = []
            for c in self._calls:
                if c.run_id == run_id and c.outcome in outcomes and c.model not in seen:
                    seen.append(c.model)
            return seen

    def list_calls(self, run_id: str | None = None) -> list[LLMCallRecord]:
        with self._lock:
            if run_id is None:
                return list(self._calls)
            return [c for c in self._calls if c.run_id == run_id]


class Accounting:
    """Router 使用的计费与预算门面：预留、结算、80% 警告与超限事件。"""

    def __init__(
        self,
        *,
        budget: BudgetCfg,
        store: AccountingStore | None = None,
        events: CoreEventSink | None = None,
        clock: Clock | None = None,
    ) -> None:
        self.budget = budget
        self.store: AccountingStore = store if store is not None else InMemoryAccountingStore()
        self.events = events
        self.clock: Clock = clock if clock is not None else SystemClock()
        self._warned_runs: set[str] = set()

    def reserve(
        self,
        *,
        run_id: str | None,
        node: str,
        est_usd: float,
        pool: Literal["normal", "report"],
        is_fallback: bool,
        timeout_s: float,
    ) -> BudgetReservation:
        now = self.clock.now_utc()
        day = self.clock.today_cn()
        try:
            return self.store.reserve(
                run_id=run_id,
                est_usd=est_usd,
                pool=pool,
                is_fallback=is_fallback,
                day=day,
                now=now,
                ttl_s=timeout_s + 60.0,
                budget=self.budget,
            )
        except LLMBudgetExceeded as exc:
            if self.events is not None:
                self.events.emit(
                    run_id=run_id,
                    node=node,
                    event_type="guardrail",
                    payload={
                        "code": "E_BUDGET_LLM",
                        "message": str(exc),
                        "severity": "block",
                        **exc.details,
                    },
                )
            raise

    def release(self, reservation: BudgetReservation | None) -> None:
        if reservation is not None:
            self.store.release(reservation.reservation_id)

    def record(self, rec: LLMCallRecord, *, reservation: BudgetReservation | None = None) -> int:
        cid = self.store.record_call(rec, reservation_id=reservation.reservation_id if reservation else None)
        if rec.run_id is not None and not rec.cache_hit:
            spent = self.store.run_spent(rec.run_id)
            if (
                self.budget.run_usd > 0
                and spent >= self.budget.run_usd * self.budget.warn_ratio
                and rec.run_id not in self._warned_runs
            ):
                self._warned_runs.add(rec.run_id)
                if self.events is not None:
                    self.events.emit(
                        run_id=rec.run_id,
                        node=rec.node,
                        event_type="llm",
                        payload={
                            "kind": "budget_warn",
                            "run_spent": spent,
                            "limit": self.budget.run_usd,
                        },
                    )
        return cid

    def run_spent(self, run_id: str) -> float:
        return self.store.run_spent(run_id)

    def remaining_normal_usd(self, run_id: str) -> float:
        """供 critic R0 判断扣掉 report 预留后的可用美元余额。"""
        eff = max(0.0, self.budget.run_usd - self.budget.report_reserve_usd)
        return max(0.0, eff - self.store.run_spent(run_id))

    def distinct_models(self, run_id: str) -> list[str]:
        return self.store.distinct_models(run_id)
