"""Ops profile 的 5 个只读运维工具（tools-and-mcp.md §3.2、agents.md §6.3）。"""

from __future__ import annotations

import re
from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from alphapilot.tools.context import ToolContext
from alphapilot.tools.errors import ToolErrorCode
from alphapilot.tools.models import (
    ToolAnnotationsSpec,
    ToolErrorInfo,
    ToolMeta,
    ToolResult,
    ToolSpec,
    canonical_to_wire,
)

# ---------- 公共数字提取与核对（agents.md §6.3 第 4 步）----------

# 跳过 ISO 日期、6 位股票代码与 Markdown 标题/有序列表编号
_ISO_DATE_RE = re.compile(r"\b(?:19|20)\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?\b")
_HEADING_NUM_RE = re.compile(r"(?m)^\s*#{1,6}\s+\d+(?:\.\d+)*\.?\s+")
_LIST_MARKER_RE = re.compile(r"(?m)^\s*\d+\.\s+")
_CODE_ID_RE = re.compile(r"\b(?:[036]\d{5}|(?:43|83|87|92)\d{4})(?:\.(?:SH|SZ|BJ|SSE|SZSE|BSE))?\b")
_NUM_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])([+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[+-]?\d+(?:\.\d+)?)(?:[eE]([+-]?\d+))?(%|bps|bp|万|亿)?"
)


def _strip_non_metric_tokens(text: str) -> str:
    cleaned = _HEADING_NUM_RE.sub(" ", text)
    cleaned = _LIST_MARKER_RE.sub(" ", cleaned)
    cleaned = _ISO_DATE_RE.sub(" ", cleaned)
    return _CODE_ID_RE.sub(" ", cleaned)


def parse_number_with_scale(match: re.Match[str]) -> tuple[float, float, float]:
    """解析单个数字 token，返回 (缩放后数值, 原始无单位数值, half_ulp 容差)。"""
    mantissa_s = match.group(1).replace(",", "")
    exp_s = match.group(2)
    unit = match.group(3) or ""

    raw_val = float(f"{mantissa_s}e{exp_s}" if exp_s is not None else mantissa_s)
    decimals = len(mantissa_s.split(".", maxsplit=1)[1]) if "." in mantissa_s else 0
    exp_i = int(exp_s) if exp_s is not None else 0
    base_half_ulp = 0.5 * (10.0 ** (-decimals + exp_i))

    scale = 1.0
    if unit == "%":
        scale = 1e-2
    elif unit in ("bp", "bps"):
        scale = 1e-4
    elif unit == "万":
        scale = 1e4
    elif unit == "亿":
        scale = 1e8

    return raw_val * scale, raw_val, base_half_ulp * scale


def extract_number_pool(text: str) -> list[float]:
    """从来源文本提取全部数值事实池（同时保留缩放值与原始值以兼容百分比/万/亿写法）。"""
    cleaned = _strip_non_metric_tokens(text)
    pool: list[float] = []
    for m in _NUM_TOKEN_RE.finditer(cleaned):
        scaled, raw, _ = parse_number_with_scale(m)
        pool.append(scaled)
        if scaled != raw:
            pool.append(raw)
    return pool


def verify_numbers_against_source(text: str, source_text: str) -> tuple[int, list[dict[str, str]]]:
    """逐一核对 text 中的每个数字是否可由 source_text 的数值池在 half-ULP 容差内解释。"""
    pool = extract_number_pool(source_text)
    cleaned = _strip_non_metric_tokens(text)
    issues: list[dict[str, str]] = []
    count = 0
    for m in _NUM_TOKEN_RE.finditer(cleaned):
        count += 1
        scaled, raw, tol = parse_number_with_scale(m)
        eff_tol = tol + 1e-12
        matched = any(abs(scaled - ref) <= eff_tol for ref in pool)
        if not matched and raw != scaled:
            # 来源若直接以百分数原值写出（无 %）也允许精确匹配
            matched = any(abs(raw - ref) <= 1e-12 for ref in pool)
        if not matched:
            issues.append({"token": m.group(0), "reason": "unsourced_number"})
    return count, issues


def _err(tool: str, code: str, message: str) -> ToolResult:
    return ToolResult(
        ok=False,
        data=None,
        error=ToolErrorInfo(code=code, message=message, retryable=False),
        warnings=[],
        trial_id=None,
        meta=ToolMeta(tool=tool, counted_trial=False),
    )


def _ok(tool: str, data: dict[str, Any]) -> ToolResult:
    return ToolResult(
        ok=True,
        data=data,
        error=None,
        warnings=[],
        trial_id=None,
        meta=ToolMeta(tool=tool, counted_trial=False),
    )


# ---------- 1. trade.state ----------


class TradeStateIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: str = Field(default="paper-main", min_length=1, max_length=64)


class PositionItemOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    symbol: str
    qty: int
    frozen_qty: int
    weight: float
    pnl: float


class KillSwitchOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    active: bool
    reason: str | None = None
    since: str | None = None


class LastReconcileOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    date: str | None = None
    status: str


class TradeStateOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    as_of: str
    nav: float
    cash: float
    gross: float
    n_positions: int
    positions: list[PositionItemOut]
    kill_switch: KillSwitchOut
    last_reconcile: LastReconcileOut


def _run_trade_state(ctx: ToolContext, params: TradeStateIn) -> ToolResult:
    if ctx.services.ops_store is None:
        return _err("trade.state", ToolErrorCode.NOT_FOUND, f"未找到账户状态：{params.account}")
    state = ctx.services.ops_store.get_trade_state(params.account)
    if state is None:
        return _err("trade.state", ToolErrorCode.NOT_FOUND, f"未找到模拟盘账户：{params.account}")
    return _ok("trade.state", state)


# ---------- 2. trade.orders ----------


OmsStatusFilter = Literal[
    "SUBMITTING",
    "NOT_TRADED",
    "PART_TRADED",
    "ALL_TRADED",
    "CANCELLED",
    "REJECTED",
    "all",
]


class TradeOrdersIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: str = Field(default="paper-main", min_length=1, max_length=64)
    date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    status: OmsStatusFilter = "all"
    limit: int = Field(default=100, ge=1, le=200)


class TradeOrderItemOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: str
    symbol: str
    direction: str
    volume: int
    price: float
    status: Literal["SUBMITTING", "NOT_TRADED", "PART_TRADED", "ALL_TRADED", "CANCELLED", "REJECTED"]
    traded: int
    ts: str


class TradeOrdersOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[TradeOrderItemOut]


def _run_trade_orders(ctx: ToolContext, params: TradeOrdersIn) -> ToolResult:
    if ctx.services.ops_store is None:
        return _err("trade.orders", ToolErrorCode.NOT_FOUND, f"未找到账户订单：{params.account}")
    dt = date.fromisoformat(params.date) if params.date is not None else None
    rows = ctx.services.ops_store.list_orders(
        account=params.account,
        trade_date=dt,
        status=params.status,
        limit=params.limit,
    )
    if rows is None:
        return _err("trade.orders", ToolErrorCode.NOT_FOUND, f"未找到模拟盘账户：{params.account}")
    return _ok("trade.orders", {"items": rows})


# ---------- 3. monitor.alerts ----------


class MonitorAlertsIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["open", "acked", "all"] = "open"
    severity: Literal["P0", "P1", "P2", "P3"] | None = None
    since: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    limit: int = Field(default=100, ge=1, le=200)


class AlertItemOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    alert_id: str
    fingerprint: str
    severity: Literal["P0", "P1", "P2", "P3"]
    title: str
    detail: str
    first_seen: str
    last_seen: str
    count: int
    status: Literal["open", "acked"]


class MonitorAlertsOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[AlertItemOut]


def _run_monitor_alerts(ctx: ToolContext, params: MonitorAlertsIn) -> ToolResult:
    if ctx.services.ops_store is None:
        return _ok("monitor.alerts", {"items": []})
    since_dt = date.fromisoformat(params.since) if params.since is not None else None
    rows = ctx.services.ops_store.list_alerts(
        status=params.status,
        severity=params.severity,
        since=since_dt,
        limit=params.limit,
    )
    return _ok("monitor.alerts", {"items": rows})


# ---------- 4. monitor.factor_health ----------


class MonitorFactorHealthIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor: str | None = Field(default=None, min_length=1, max_length=64)
    recent: int = Field(default=6, ge=3, le=24)


class FactorHealthItemOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    factor: str
    ic_long: float
    ic_recent: float
    pos_ratio_recent: float
    status: str
    psi: float
    psi_status: str


class MonitorFactorHealthOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[FactorHealthItemOut]


def _run_monitor_factor_health(ctx: ToolContext, params: MonitorFactorHealthIn) -> ToolResult:
    if ctx.services.ops_store is None:
        return _err("monitor.factor_health", ToolErrorCode.NOT_FOUND, "未配置运维健康数据源")
    rows = ctx.services.ops_store.list_factor_health(factor=params.factor, recent=params.recent)
    if rows is None:
        return _err("monitor.factor_health", ToolErrorCode.NOT_FOUND, f"未找到因子健康记录：{params.factor}")
    return _ok("monitor.factor_health", {"items": rows})


# ---------- 5. report.verify_numbers ----------


class DailyReportSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["daily_report"]
    id: str = Field(min_length=1, max_length=64)


class RunReportSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["run_report"]
    id: str = Field(min_length=1, max_length=64)


class TextReportSource(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["text"]
    text: str = Field(max_length=100_000)


ReportSource = Annotated[DailyReportSource | RunReportSource | TextReportSource, Field(discriminator="kind")]


class ReportVerifyNumbersIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(max_length=50_000)
    source: ReportSource


class NumberIssueOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    token: str
    reason: str


class ReportVerifyNumbersOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ok: bool
    n_numbers: int
    issues: list[NumberIssueOut]


def _run_report_verify_numbers(ctx: ToolContext, params: ReportVerifyNumbersIn) -> ToolResult:
    src = params.source
    if isinstance(src, TextReportSource):
        source_text = src.text
    else:
        if ctx.services.ops_store is None:
            return _err("report.verify_numbers", ToolErrorCode.NOT_FOUND, f"未找到来源报告：{src.kind}/{src.id}")
        loaded = ctx.services.ops_store.get_report_text(kind=src.kind, report_id=src.id)
        if loaded is None:
            return _err("report.verify_numbers", ToolErrorCode.NOT_FOUND, f"未找到来源报告：{src.kind}/{src.id}")
        source_text = loaded

    n_numbers, issues = verify_numbers_against_source(params.text, source_text)
    return _ok(
        "report.verify_numbers",
        {
            "ok": len(issues) == 0,
            "n_numbers": n_numbers,
            "issues": issues,
        },
    )


def build_ops_tool_specs() -> list[ToolSpec]:
    """构造 5 个只读运维工具的 ToolSpec（全部不计 trial）。"""
    ro = ToolAnnotationsSpec(read_only_hint=True, idempotent_hint=True)
    return [
        ToolSpec(
            name="trade.state",
            wire_name=canonical_to_wire("trade.state"),
            description="查询模拟盘账户当前净值、现金、持仓（≤200）、kill-switch 与最近对账状态（只读）。",
            profiles=frozenset({"ops"}),
            counts_trial=False,
            input_model=TradeStateIn,
            output_model=TradeStateOut,
            fn=_run_trade_state,
            timeout_s=10.0,
            max_items=200,
            annotations=ro,
        ),
        ToolSpec(
            name="trade.orders",
            wire_name=canonical_to_wire("trade.orders"),
            description="按账户、日期与 OMS 6 态查询订单列表（只读）。",
            profiles=frozenset({"ops"}),
            counts_trial=False,
            input_model=TradeOrdersIn,
            output_model=TradeOrdersOut,
            fn=_run_trade_orders,
            timeout_s=10.0,
            max_items=200,
            annotations=ro,
        ),
        ToolSpec(
            name="monitor.alerts",
            wire_name=canonical_to_wire("monitor.alerts"),
            description="按状态（open/acked/all）、严重级别（P0–P3）与时间范围查询监控告警（只读）。",
            profiles=frozenset({"ops"}),
            counts_trial=False,
            input_model=MonitorAlertsIn,
            output_model=MonitorAlertsOut,
            fn=_run_monitor_alerts,
            timeout_s=10.0,
            max_items=200,
            annotations=ro,
        ),
        ToolSpec(
            name="monitor.factor_health",
            wire_name=canonical_to_wire("monitor.factor_health"),
            description="查询上线因子的长期/近期 IC、胜率、衰减状态与 PSI 漂移指标（只读）。",
            profiles=frozenset({"ops"}),
            counts_trial=False,
            input_model=MonitorFactorHealthIn,
            output_model=MonitorFactorHealthOut,
            fn=_run_monitor_factor_health,
            timeout_s=10.0,
            max_items=200,
            annotations=ro,
        ),
        ToolSpec(
            name="report.verify_numbers",
            wire_name=canonical_to_wire("report.verify_numbers"),
            description="将待校验文本中的全部数字与来源报告/事实文本逐一核对，检出无来源数字（只读）。",
            profiles=frozenset({"ops"}),
            counts_trial=False,
            input_model=ReportVerifyNumbersIn,
            output_model=ReportVerifyNumbersOut,
            fn=_run_report_verify_numbers,
            timeout_s=10.0,
            max_items=200,
            annotations=ro,
        ),
    ]
