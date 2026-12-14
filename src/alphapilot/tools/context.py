"""ToolContext、数据截止视图（IsDataView / HoldoutDataView）与仓储协议（tools-and-mcp.md §2.1、§4.1）。"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Protocol

import pandas as pd

from alphapilot.core.clock import Clock
from alphapilot.data.panel import FactorPanel
from alphapilot.quant.dsl.fields import daily_fields
from alphapilot.quant.research.splits import SampleSplit
from alphapilot.quant.research.timing import forward_returns
from alphapilot.quant.rules.tradability import tradable_status
from alphapilot.tools.errors import DataCutoffViolation, ProfileForbidden, ToolErrorCode
from alphapilot.tools.ledger import TrialLedger
from alphapilot.tools.models import ToolProfile

ActorKind = Literal["agent", "user", "mcp-client"]


@dataclass(frozen=True)
class Actor:
    """工具调用者身份（tools-and-mcp.md §2.1）。"""

    kind: ActorKind
    id: str
    roles: frozenset[str] = frozenset()
    api_key_id: str | None = None


@dataclass(frozen=True)
class BudgetView:
    """预算只读快照（用于展示与返回元信息；原子扣减由 ledger.reserve 完成）。"""

    trials_max: int
    trials_used: int
    llm_usd_max: float = 0.0
    llm_usd_used: float = 0.0


def slice_panel(panel: FactorPanel, *, end_date: date) -> FactorPanel:
    """将面板严格截断至 <= end_date，阻断未来数据泄漏。"""
    end_ts = pd.Timestamp(end_date)
    keep = panel.dates <= end_ts
    idx = panel.dates[keep]
    fin = panel.fin
    if not fin.empty and "ann_date" in fin.columns:
        ann = pd.to_datetime(fin["ann_date"], errors="coerce")
        fin = fin.loc[ann.isna() | (ann <= end_ts)].copy()
    alt_sliced = {k: df.loc[idx].copy() for k, df in panel.alt_fields.items()}
    return FactorPanel(
        open=panel.open.loc[idx].copy(),
        high=panel.high.loc[idx].copy(),
        low=panel.low.loc[idx].copy(),
        close=panel.close.loc[idx].copy(),
        volume=panel.volume.loc[idx].copy(),
        amount=panel.amount.loc[idx].copy(),
        adj_factor=panel.adj_factor.loc[idx].copy(),
        float_shares=panel.float_shares.loc[idx].copy(),
        total_shares=panel.total_shares.loc[idx].copy(),
        info=panel.info.copy(),
        fin=fin,
        bench=panel.bench.loc[idx].copy(),
        is_synthetic=panel.is_synthetic,
        notes=list(panel.notes),
        snapshot_id=panel.snapshot_id,
        alt_fields=alt_sliced,
    )


class IsDataView:
    """受 G1 护栏约束的样本内数据视图：严格截断至 split.is_end，标签再裁掉跨界尾部。"""

    def __init__(
        self,
        panel: FactorPanel,
        *,
        snapshot_id: str,
        split: SampleSplit,
        horizon: int,
        sample_every: int,
        universe_id: str = "course_panel_v1",
        known_biases: Sequence[str] = (),
        requested_end: date | None = None,
        strict_cutoff: bool = False,
    ) -> None:
        if panel.snapshot_id is not None and panel.snapshot_id != snapshot_id:
            raise DataCutoffViolation(
                f"快照不一致：期望 {snapshot_id}，实际 {panel.snapshot_id}",
                code=ToolErrorCode.SNAPSHOT_MISMATCH,
            )
        truncated = False
        eff_end = split.is_end
        if requested_end is not None and requested_end > split.is_end:
            if strict_cutoff:
                raise DataCutoffViolation(
                    f"请求截止日 {requested_end.isoformat()} 超过 IS 截止日",
                    code=ToolErrorCode.DATA_CUTOFF,
                )
            truncated = True
        elif requested_end is not None:
            eff_end = requested_end

        self.snapshot_id = snapshot_id
        self.split = split
        self.horizon = horizon
        self.sample_every = sample_every
        self.universe_id = universe_id
        self.known_biases: tuple[str, ...] = tuple(known_biases)
        self.truncated = truncated
        self.panel_is = slice_panel(panel, end_date=eff_end)
        self.is_synthetic = self.panel_is.is_synthetic
        self._fields: dict[str, pd.DataFrame] | None = None
        self._signal_dates: pd.DatetimeIndex | None = None
        self._fwd_returns: pd.DataFrame | None = None
        self._tradable: pd.DataFrame | None = None

    @property
    def fields(self) -> dict[str, pd.DataFrame]:
        if self._fields is None:
            self._fields = daily_fields(self.panel_is)
        return self._fields

    @property
    def signal_dates(self) -> pd.DatetimeIndex:
        if self._signal_dates is None:
            self._signal_dates = self.split.is_signal_dates(
                self.panel_is.dates,
                horizon=self.horizon,
                sample_every=self.sample_every,
            )
        return self._signal_dates

    @property
    def forward_returns(self) -> pd.DataFrame:
        if self._fwd_returns is None:
            self._fwd_returns = forward_returns(self.panel_is, self.signal_dates, self.horizon)
        return self._fwd_returns

    @property
    def tradable_mask(self) -> pd.DataFrame:
        if self._tradable is None:
            self._tradable = tradable_status(self.panel_is, self.signal_dates)["all"]
        return self._tradable


class HoldoutDataView:
    """仅供 internal profile 使用的 HOLDOUT 视图（严格截断至 split.holdout_end）。"""

    def __init__(
        self,
        panel: FactorPanel,
        *,
        snapshot_id: str,
        split: SampleSplit,
        horizon: int,
        sample_every: int,
    ) -> None:
        if panel.snapshot_id is not None and panel.snapshot_id != snapshot_id:
            raise DataCutoffViolation(
                f"快照不一致：期望 {snapshot_id}，实际 {panel.snapshot_id}",
                code=ToolErrorCode.SNAPSHOT_MISMATCH,
            )
        self.snapshot_id = snapshot_id
        self.split = split
        self.horizon = horizon
        self.sample_every = sample_every
        self.panel_holdout = slice_panel(panel, end_date=split.holdout_end)
        self._fields: dict[str, pd.DataFrame] | None = None
        self._signal_dates: pd.DatetimeIndex | None = None
        self._fwd_returns: pd.DataFrame | None = None
        self._tradable: pd.DataFrame | None = None

    @property
    def fields(self) -> dict[str, pd.DataFrame]:
        if self._fields is None:
            self._fields = daily_fields(self.panel_holdout)
        return self._fields

    @property
    def signal_dates(self) -> pd.DatetimeIndex:
        if self._signal_dates is None:
            self._signal_dates = self.split.holdout_signal_dates(
                self.panel_holdout.dates,
                horizon=self.horizon,
                sample_every=self.sample_every,
            )
        return self._signal_dates

    @property
    def forward_returns(self) -> pd.DataFrame:
        if self._fwd_returns is None:
            self._fwd_returns = forward_returns(self.panel_holdout, self.signal_dates, self.horizon)
        return self._fwd_returns

    @property
    def tradable_mask(self) -> pd.DataFrame:
        if self._tradable is None:
            self._tradable = tradable_status(self.panel_holdout, self.signal_dates)["all"]
        return self._tradable


@dataclass(frozen=True)
class ApprovalRecord:
    """审批记录只读快照（工具层只能读取或创建 pending，绝无审批权限）。"""

    approval_id: str
    run_id: str
    gate: Literal["holdout", "register", "ops"]
    round: int
    status: Literal["pending", "approved", "rejected", "expired"]
    payload: dict[str, Any] = field(default_factory=dict)
    selected_candidate_keys: tuple[str, ...] = ()
    names: dict[str, str] = field(default_factory=dict)
    decided_by: str | None = None
    reason: str | None = None
    created_at: datetime | None = None


class ApprovalReader(Protocol):
    """受限审批接口（G4 护栏）：只允许读取与幂等创建 pending，严禁提供 decide()。"""

    def get(self, approval_id: str) -> ApprovalRecord | None: ...

    def ensure_pending(
        self,
        *,
        run_id: str,
        gate: Literal["holdout", "register", "ops"],
        round: int,
        payload: Mapping[str, Any],
    ) -> ApprovalRecord: ...

    def next_round(self, *, run_id: str, gate: Literal["holdout", "register", "ops"]) -> int: ...

    def has_fingerprint(self, fingerprint: str) -> bool: ...


@dataclass(frozen=True)
class FactorRecord:
    """因子库记录。"""

    factor_id: int
    name: str
    expr: str
    canonical_hash: str
    kind: Literal["builtin", "baseline", "dsl"]
    status: Literal["draft", "candidate", "approved", "production", "retired", "rejected"]
    trial_id: int | None = None
    rationale: str = ""
    run_id: str | None = None


class FactorRepository(Protocol):
    """因子库仓储接口。"""

    def list_research_visible(self) -> list[FactorRecord]:
        """仅返回 production 与 baseline 因子（供 registry.list 与脱敏对比）。"""
        ...

    def list_correlation_targets(self) -> list[FactorRecord]:
        """返回参与 max_corr 计算的 production、baseline 与 approved 因子。"""
        ...

    def propose_candidates(
        self,
        *,
        run_id: str,
        items: Sequence[tuple[int, str, str, str, str]],
    ) -> list[FactorRecord]:
        """创建 candidate 因子：每项为 (trial_id, name_suggestion, expr, canonical_hash, rationale)。"""
        ...

    def approve_for_register(
        self,
        *,
        approval_id: str,
        selected_keys: Sequence[str],
        names: Mapping[str, str],
        proposed_items: Sequence[Mapping[str, Any]],
    ) -> list[FactorRecord]: ...


@dataclass(frozen=True)
class BacktestRecord:
    """回测结果记录。"""

    backtest_id: str
    run_id: str | None
    trial_id: int
    bt_trial_id: int
    window: Literal["IS", "HOLDOUT"]
    method: str
    top_n: int
    n_quantiles: int
    idempotency_key: str
    metrics: dict[str, Any]
    nav_path: str | None = None


class BacktestRepository(Protocol):
    """回测仓储接口。"""

    def find_by_idempotency_key(self, idempotency_key: str) -> BacktestRecord | None: ...

    def save(self, record: BacktestRecord) -> BacktestRecord: ...

    def get(self, backtest_id: str) -> BacktestRecord | None: ...


class OpsDataStore(Protocol):
    """运维只读工具数据源（FORWARD / 模拟盘 / 监控）。"""

    def get_trade_state(self, account: str) -> dict[str, Any] | None: ...

    def list_orders(
        self,
        *,
        account: str,
        trade_date: date | None = None,
        status: str | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]] | None: ...

    def list_alerts(
        self,
        *,
        status: str | None = None,
        severity: str | None = None,
        since: date | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]: ...

    def list_factor_health(
        self,
        *,
        factor: str | None = None,
        recent: int = 6,
    ) -> list[dict[str, Any]] | None: ...

    def get_report_text(self, *, kind: Literal["daily_report", "run_report"], report_id: str) -> str | None: ...


class EventSink(Protocol):
    """事件记录接口（agent_events）。"""

    def emit(self, *, run_id: str, node: str, event_type: str, payload: Mapping[str, Any]) -> None: ...


class AuditSink(Protocol):
    """审计日志接口（audit_log）。"""

    def record(
        self,
        *,
        actor: str,
        action: str,
        subject: str,
        after: Mapping[str, Any],
    ) -> None: ...


class SessionLimiter(Protocol):
    """会话并发与频率限制器（G6）。"""

    def acquire(self, *, session_id: str, counts_trial: bool) -> Callable[[], None]: ...


class AltRagStore(Protocol):
    """Point-in-Time 研报/公告检索引擎协议（供 rag.search_reports 工具调用，M8）。"""

    def search(
        self,
        query: str,
        *,
        as_of: datetime,
        as_of_trade_date: date | None = None,
        symbol: str | None = None,
        doc_types: Sequence[str] | None = None,
        top_k: int = 5,
    ) -> list[dict[str, Any]]: ...


@dataclass(frozen=True)
class ToolServices:
    """工具依赖集合（注入给 ToolContext，避免 tools 层依赖 db/services）。"""

    data_view_factory: Callable[[ToolContext, date | None], IsDataView]
    holdout_view_factory: Callable[[ToolContext], HoldoutDataView] | None
    factor_repo: FactorRepository
    approval_reader: ApprovalReader
    backtest_repo: BacktestRepository
    events: EventSink
    audit: AuditSink
    ops_store: OpsDataStore | None = None
    session_limiter: SessionLimiter | None = None
    run_kind_lookup: Callable[[str], Literal["research", "interactive"]] | None = None
    max_cutoff_lookup: Callable[[str], date | None] | None = None
    alt_rag_store: AltRagStore | None = None


@dataclass(frozen=True)
class ToolContext:
    """工具调用上下文（tools-and-mcp.md §2.1）。"""

    run_id: str
    actor: Actor
    profile: ToolProfile
    snapshot_id: str
    split: SampleSplit
    budget: BudgetView
    ledger: TrialLedger
    clock: Clock
    services: ToolServices
    idempotency_key: str | None = None
    horizon: int = 5
    sample_every: int = 5
    holdout_limit: int = 5
    holdout_corr_threshold: float = 0.95
    strict_cutoff: bool = False
    strict_redaction: bool = False
    session_id: str | None = None
    node: str = "tool"
    extra_approval_payload: Mapping[str, Any] | None = None

    def require_profile(self, allowed: frozenset[ToolProfile], tool_name: str) -> None:
        if self.profile not in allowed:
            raise ProfileForbidden(
                f"当前 profile={self.profile!r} 不允许调用工具 {tool_name!r}",
                details={"profile": self.profile, "tool": tool_name},
            )
