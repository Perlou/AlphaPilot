"""内存版工具存储实现（供 M2 单测/MCP 联调与 M3 Agent Harness 复用）。

严守 R10：本模块不提供任何审批决策方法（审批由 services/approvals 或测试夹具外部写入）。
"""

from __future__ import annotations

import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal

from alphapilot.core.clock import Clock, SystemClock
from alphapilot.core.ids import new_id
from alphapilot.data.panel import FactorPanel
from alphapilot.quant.alt.chunker import TextChunk
from alphapilot.quant.alt.retriever import PitBm25Retriever
from alphapilot.tools.context import (
    AltRagStore,
    ApprovalRecord,
    BacktestRecord,
    FactorRecord,
    HoldoutDataView,
    IsDataView,
    ToolContext,
    ToolServices,
)
from alphapilot.tools.errors import ToolErrorCode, ToolFailure
from alphapilot.tools.guards import InMemorySessionLimiter
from alphapilot.tools.ledger import InMemoryLedger


@dataclass(frozen=True)
class AgentEventRecord:
    """单条内存事件记录（event_id 严格递增）。"""

    event_id: int
    run_id: str
    node: str
    event_type: str
    payload: dict[str, Any]
    created_at: datetime


@dataclass(frozen=True)
class AuditLogRecord:
    """单条内存审计日志记录。"""

    audit_id: int
    actor: str
    action: str
    subject: str
    after: dict[str, Any]
    created_at: datetime


@dataclass
class InteractiveRunRecord:
    """MCP 外部会话映射的 interactive run 内存记录。"""

    run_id: str
    kind: Literal["research", "interactive"]
    goal: str
    actor_id: str
    snapshot_id: str
    max_trials: int
    status: Literal["running", "completed", "cancelled", "failed"] = "running"
    manifest: dict[str, Any] | None = None
    created_at: datetime | None = None
    completed_at: datetime | None = None


class InMemoryEventSink:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self.records: list[AgentEventRecord] = []

    def emit(self, *, run_id: str, node: str, event_type: str, payload: Mapping[str, Any]) -> None:
        with self._lock:
            rec = AgentEventRecord(
                event_id=len(self.records) + 1,
                run_id=run_id,
                node=node,
                event_type=event_type,
                payload=dict(payload),
                created_at=self._clock.now_utc(),
            )
            self.records.append(rec)


class InMemoryAuditSink:
    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self.records: list[AuditLogRecord] = []

    def record(self, *, actor: str, action: str, subject: str, after: Mapping[str, Any]) -> None:
        with self._lock:
            rec = AuditLogRecord(
                audit_id=len(self.records) + 1,
                actor=actor,
                action=action,
                subject=subject,
                after=dict(after),
                created_at=self._clock.now_utc(),
            )
            self.records.append(rec)


class InMemoryApprovalReader:
    """受限内存审批仓储（G4：仅读与 ensure_pending，无任何审批决策函数）。"""

    def __init__(self, clock: Clock) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._by_id: dict[str, ApprovalRecord] = {}
        self._by_gate_key: dict[tuple[str, str, int], str] = {}
        self._fingerprints: set[str] = set()

    def get(self, approval_id: str) -> ApprovalRecord | None:
        with self._lock:
            return self._by_id.get(approval_id)

    def ensure_pending(
        self,
        *,
        run_id: str,
        gate: Literal["holdout", "register", "ops"],
        round: int,
        payload: Mapping[str, Any],
    ) -> ApprovalRecord:
        with self._lock:
            gkey = (run_id, gate, round)
            existing_id = self._by_gate_key.get(gkey)
            if existing_id is not None:
                return self._by_id[existing_id]
            aid = new_id("apv")
            rec = ApprovalRecord(
                approval_id=aid,
                run_id=run_id,
                gate=gate,
                round=round,
                status="pending",
                payload=dict(payload),
                created_at=self._clock.now_utc(),
            )
            self._by_id[aid] = rec
            self._by_gate_key[gkey] = aid
            fp = payload.get("fingerprint")
            if isinstance(fp, str) and fp:
                self._fingerprints.add(fp)
            return rec

    def next_round(self, *, run_id: str, gate: Literal["holdout", "register", "ops"]) -> int:
        with self._lock:
            existing = [r for (rid, g, r) in self._by_gate_key if rid == run_id and g == gate]
            return (max(existing) + 1) if existing else 0

    def has_fingerprint(self, fingerprint: str) -> bool:
        with self._lock:
            return fingerprint in self._fingerprints

    def list_all(self) -> list[ApprovalRecord]:
        with self._lock:
            return list(self._by_id.values())


class InMemoryFactorRepository:
    """内存因子库（维护名称冲突、live hash 冲突与受控可见性）。"""

    def __init__(self, seed_factors: Sequence[FactorRecord] = ()) -> None:
        self._lock = threading.Lock()
        self._records: dict[int, FactorRecord] = {f.factor_id: f for f in seed_factors}
        self._next_id = max(self._records.keys(), default=0) + 1

    def add_seed(self, rec: FactorRecord) -> FactorRecord:
        with self._lock:
            fid = rec.factor_id if rec.factor_id > 0 else self._next_id
            self._next_id = max(self._next_id, fid + 1)
            stored = FactorRecord(
                factor_id=fid,
                name=rec.name,
                expr=rec.expr,
                canonical_hash=rec.canonical_hash,
                kind=rec.kind,
                status=rec.status,
                trial_id=rec.trial_id,
                rationale=rec.rationale,
                run_id=rec.run_id,
            )
            self._records[fid] = stored
            return stored

    def list_all(self) -> list[FactorRecord]:
        with self._lock:
            return list(self._records.values())

    def list_research_visible(self) -> list[FactorRecord]:
        with self._lock:
            return [f for f in self._records.values() if f.status == "production" or f.kind == "baseline"]

    def list_correlation_targets(self) -> list[FactorRecord]:
        with self._lock:
            return [f for f in self._records.values() if f.status in ("production", "approved") or f.kind == "baseline"]

    def propose_candidates(
        self,
        *,
        run_id: str,
        items: Sequence[tuple[int, str, str, str, str]],
    ) -> list[FactorRecord]:
        with self._lock:
            live_names = {f.name for f in self._records.values() if f.status not in ("rejected", "retired")}
            live_hashes = {f.canonical_hash for f in self._records.values() if f.status not in ("rejected", "retired")}
            seen_names: set[str] = set()
            seen_hashes: set[str] = set()
            for _tid, name, _expr, chash, _rat in items:
                if name in live_names or name in seen_names:
                    raise ToolFailure(f"因子名称已存在或冲突：{name}", code=ToolErrorCode.CONFLICT)
                if chash in live_hashes or chash in seen_hashes:
                    raise ToolFailure(
                        f"因子表达式已在库中（canonical_hash 冲突）：{chash[:12]}",
                        code=ToolErrorCode.CONFLICT,
                    )
                seen_names.add(name)
                seen_hashes.add(chash)

            created: list[FactorRecord] = []
            for tid, name, expr, chash, rat in items:
                fid = self._next_id
                self._next_id += 1
                rec = FactorRecord(
                    factor_id=fid,
                    name=name,
                    expr=expr,
                    canonical_hash=chash,
                    kind="dsl",
                    status="candidate",
                    trial_id=tid,
                    rationale=rat,
                    run_id=run_id,
                )
                self._records[fid] = rec
                created.append(rec)
            return created

    def approve_for_register(
        self,
        *,
        approval_id: str,
        selected_keys: Sequence[str],
        names: Mapping[str, str],
        proposed_items: Sequence[Mapping[str, Any]],
    ) -> list[FactorRecord]:
        _ = approval_id
        with self._lock:
            selected_set = set(selected_keys)
            by_key: dict[str, Mapping[str, Any]] = {
                str(it.get("candidate_key") or str(it.get("canonical_hash", ""))[:12]): it for it in proposed_items
            }
            updated: list[FactorRecord] = []
            for key in selected_keys:
                item = by_key.get(key)
                if item is None:
                    continue
                target_fid = int(item["factor_id"])
                cur = self._records.get(target_fid)
                if cur is None:
                    continue
                final_name = names.get(key) or str(item.get("suggested_name") or cur.name)
                if final_name != cur.name and any(
                    f.name == final_name and f.factor_id != cur.factor_id and f.status not in ("rejected", "retired")
                    for f in self._records.values()
                ):
                    raise ToolFailure(f"因子名称冲突：{final_name}", code=ToolErrorCode.CONFLICT)
                if key in selected_set:
                    approved_rec = FactorRecord(
                        factor_id=cur.factor_id,
                        name=final_name,
                        expr=cur.expr,
                        canonical_hash=cur.canonical_hash,
                        kind=cur.kind,
                        status="approved",
                        trial_id=cur.trial_id,
                        rationale=cur.rationale,
                        run_id=cur.run_id,
                    )
                    self._records[cur.factor_id] = approved_rec
                    updated.append(approved_rec)
            return updated


class InMemoryBacktestRepository:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._by_id: dict[str, BacktestRecord] = {}
        self._by_idem: dict[str, BacktestRecord] = {}

    def find_by_idempotency_key(self, idempotency_key: str) -> BacktestRecord | None:
        with self._lock:
            return self._by_idem.get(idempotency_key)

    def save(self, record: BacktestRecord) -> BacktestRecord:
        with self._lock:
            existing = self._by_idem.get(record.idempotency_key)
            if existing is not None:
                return existing
            self._by_id[record.backtest_id] = record
            self._by_idem[record.idempotency_key] = record
            return record

    def get(self, backtest_id: str) -> BacktestRecord | None:
        with self._lock:
            return self._by_id.get(backtest_id)


@dataclass
class InMemoryOpsDataStore:
    """内存版 Ops 只读数据存储（供 M2 运维工具与测试使用）。"""

    trade_states: dict[str, dict[str, Any]] = field(default_factory=dict)
    orders: dict[str, list[dict[str, Any]]] = field(default_factory=dict)
    alerts: list[dict[str, Any]] = field(default_factory=list)
    factor_health: list[dict[str, Any]] = field(default_factory=list)
    daily_reports: dict[str, str] = field(default_factory=dict)
    run_reports: dict[str, str] = field(default_factory=dict)

    def get_trade_state(self, account: str) -> dict[str, Any] | None:
        raw = self.trade_states.get(account)
        return dict(raw) if raw is not None else None

    def list_orders(
        self,
        *,
        account: str,
        trade_date: date | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]] | None:
        rows = self.orders.get(account)
        if rows is None:
            return None
        out: list[dict[str, Any]] = []
        for row in rows:
            if trade_date is not None and not str(row.get("ts", "")).startswith(trade_date.isoformat()):
                continue
            if status is not None and status != "all" and row.get("status") != status:
                continue
            out.append(dict(row))
            if len(out) >= limit:
                break
        return out

    def list_alerts(
        self,
        *,
        status: str | None = None,
        severity: str | None = None,
        since: date | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in self.alerts:
            if status is not None and status != "all" and row.get("status") != status:
                continue
            if severity is not None and row.get("severity") != severity:
                continue
            if since is not None:
                seen = str(row.get("last_seen") or row.get("first_seen") or "")[:10]
                if seen and seen < since.isoformat():
                    continue
            out.append(dict(row))
            if len(out) >= limit:
                break
        return out

    def list_factor_health(
        self,
        *,
        factor: str | None = None,
        recent: int = 6,
    ) -> list[dict[str, Any]] | None:
        _ = recent
        if factor is None:
            return [dict(r) for r in self.factor_health]
        matched = [dict(r) for r in self.factor_health if r.get("factor") == factor]
        return matched if matched else None

    def get_report_text(self, *, kind: Literal["daily_report", "run_report"], report_id: str) -> str | None:
        if kind == "daily_report":
            return self.daily_reports.get(report_id)
        return self.run_reports.get(report_id)


class InMemoryAltRagStore:
    """内存版 Point-in-Time 研报检索仓储（封装 PitBm25Retriever，满足 AltRagStore 协议）。"""

    def __init__(self, chunks: Sequence[TextChunk] = ()) -> None:
        self._retriever = PitBm25Retriever(chunks)

    def add_chunks(self, chunks: Sequence[TextChunk]) -> None:
        self._retriever.add_chunks(chunks)

    def search(
        self,
        query: str,
        *,
        as_of: datetime,
        as_of_trade_date: date | None = None,
        symbol: str | None = None,
        doc_types: Sequence[str] | None = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]:
        hits = self._retriever.search(
            query,
            as_of=as_of,
            as_of_trade_date=as_of_trade_date,
            symbol=symbol,
            doc_types=doc_types,
            top_k=top_k,
        )
        return [
            {
                "chunk_id": h.chunk_id,
                "doc_id": h.doc_id,
                "score": h.score,
                "content": h.content,
                "published_at": h.published_at.isoformat(),
                "effective_trade_date": h.effective_trade_date.isoformat() if h.effective_trade_date else None,
                "symbol": h.symbol,
                "doc_type": h.doc_type,
                "is_synthetic": h.is_synthetic,
                "title": h.title,
            }
            for h in hits
        ]


class InMemoryStores:
    """打包 M2/M3 所需的全部内存仓储（单一状态根）。"""

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        default_run_max_trials: int = 30,
        daily_trial_cap: int = 200,
        api_key_daily_cap: int = 60,
        seed_factors: Sequence[FactorRecord] = (),
        ops_store: InMemoryOpsDataStore | None = None,
        session_limiter: InMemorySessionLimiter | None = None,
        alt_rag_store: AltRagStore | None = None,
    ) -> None:
        self.clock: Clock = clock if clock is not None else SystemClock()
        self.ledger = InMemoryLedger(
            default_run_max_trials=default_run_max_trials,
            daily_trial_cap=daily_trial_cap,
            api_key_daily_cap=api_key_daily_cap,
            clock=self.clock,
        )
        self.factors = InMemoryFactorRepository(seed_factors=seed_factors)
        self.approvals = InMemoryApprovalReader(self.clock)
        self.backtests = InMemoryBacktestRepository()
        self.events = InMemoryEventSink(self.clock)
        self.audit = InMemoryAuditSink(self.clock)
        self.ops_store = ops_store if ops_store is not None else InMemoryOpsDataStore()
        self.session_limiter = session_limiter if session_limiter is not None else InMemorySessionLimiter()
        self.alt_rag_store: AltRagStore = alt_rag_store if alt_rag_store is not None else InMemoryAltRagStore()
        self.runs: dict[str, InteractiveRunRecord] = {}
        self.run_cutoffs: dict[str, date | None] = {}

    def register_run(self, rec: InteractiveRunRecord) -> None:
        self.runs[rec.run_id] = rec
        self.ledger.configure_run(rec.run_id, max_trials=rec.max_trials)

    def build_services(
        self,
        panel: FactorPanel,
        *,
        universe_id: str = "course_panel_v1",
        known_biases: Sequence[str] = (),
    ) -> ToolServices:
        is_cache: dict[tuple[str, str, int, int, date | None], IsDataView] = {}
        ho_cache: dict[tuple[str, str, int, int], HoldoutDataView] = {}
        lock = threading.Lock()

        def _data_view_factory(ctx: ToolContext, requested_end: date | None = None) -> IsDataView:
            key = (ctx.snapshot_id, ctx.split.split_id, ctx.horizon, ctx.sample_every, requested_end)
            with lock:
                cached = is_cache.get(key)
                if cached is not None:
                    return cached
                view = IsDataView(
                    panel,
                    snapshot_id=ctx.snapshot_id,
                    split=ctx.split,
                    horizon=ctx.horizon,
                    sample_every=ctx.sample_every,
                    universe_id=universe_id,
                    known_biases=known_biases,
                    requested_end=requested_end,
                    strict_cutoff=ctx.strict_cutoff,
                )
                is_cache[key] = view
                return view

        def _holdout_view_factory(ctx: ToolContext) -> HoldoutDataView:
            key = (ctx.snapshot_id, ctx.split.split_id, ctx.horizon, ctx.sample_every)
            with lock:
                cached = ho_cache.get(key)
                if cached is not None:
                    return cached
                view = HoldoutDataView(
                    panel,
                    snapshot_id=ctx.snapshot_id,
                    split=ctx.split,
                    horizon=ctx.horizon,
                    sample_every=ctx.sample_every,
                )
                ho_cache[key] = view
                return view

        def _run_kind(run_id: str) -> Literal["research", "interactive"]:
            run = self.runs.get(run_id)
            return run.kind if run is not None else "research"

        def _max_cutoff(run_id: str) -> date | None:
            return self.run_cutoffs.get(run_id)

        return ToolServices(
            data_view_factory=_data_view_factory,
            holdout_view_factory=_holdout_view_factory,
            factor_repo=self.factors,
            approval_reader=self.approvals,
            backtest_repo=self.backtests,
            events=self.events,
            audit=self.audit,
            ops_store=self.ops_store,
            session_limiter=self.session_limiter,
            run_kind_lookup=_run_kind,
            max_cutoff_lookup=_max_cutoff,
            alt_rag_store=self.alt_rag_store,
        )
