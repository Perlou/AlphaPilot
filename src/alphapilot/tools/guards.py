"""六大护栏（G1–G6）与输出脱敏/净化器（tools-and-mcp.md §4 & §8）。"""

from __future__ import annotations

import re
import threading
import time
from collections import deque
from collections.abc import Callable
from datetime import date
from typing import Any

import numpy as np
import pandas as pd
from scipy.stats import spearmanr

from alphapilot.quant.dsl.evaluate import evaluate
from alphapilot.tools.context import ApprovalRecord, IsDataView, ToolContext
from alphapilot.tools.errors import (
    ApprovalForbidden,
    HoldoutViolation,
    RateLimitExceeded,
    RedactionViolation,
    ToolErrorCode,
)
from alphapilot.tools.models import ToolResult

# G5：绝对禁止出现在对外工具输出中的字段键（research/ops）
DENY_KEYS: frozenset[str] = frozenset({"holdout_metrics", "holdout_ic", "holdout_p", "ho_metrics", "ho_ic"})
DENY_KEY_PREFIXES: tuple[str, ...] = ("holdout_", "ho_")

# 日期匹配：YYYY-MM-DD / YYYY/MM/DD / YYYYMMDD / YYYY年M月(D日)
DATE_ISO_RE = re.compile(r"\b(19|20)\d{2}[-/](0?[1-9]|1[0-2])([-/](0?[1-9]|[12]\d|3[01]))?\b")
DATE_COMPACT_RE = re.compile(r"\b(19|20)\d{2}(0[1-9]|1[0-2])(0[1-9]|[12]\d|3[01])\b")
DATE_CN_RE = re.compile(r"(19|20)\d{2}\s*年(\s*(0?[1-9]|1[0-2])\s*月(\s*(0?[1-9]|[12]\d|3[01])\s*日)?)?")
# A 股（沪深主板/创业板/科创板）+ 北交所（43/83/87/92）股票代码
STOCK_CODE_RE = re.compile(r"\b([036]\d{5}|(43|83|87|92)\d{4})(\.(SH|SZ|BJ|SSE|SZSE|BSE))?\b")
# 文本净化（Prompt Injection 防护 §8.1）
CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
HTML_TAG_RE = re.compile(r"<[^>]+>")


def sanitize_text(text: str, *, max_len: int = 500) -> str:
    """写入前净化自由文本：去控制字符、折叠 Markdown 链接与 HTML 标签、截断长度。"""
    cleaned = CONTROL_CHAR_RE.sub("", text)
    cleaned = MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = HTML_TAG_RE.sub("", cleaned)
    cleaned = cleaned.strip()
    if len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


def _date_in_holdout(match_text: str, ho_start: date, ho_end: date) -> bool:
    """判断字符串中的日期片段是否落在 HOLDOUT 区间内。"""
    digits = re.findall(r"\d+", match_text)
    if len(digits) == 1 and len(digits[0]) == 8:
        y, m, d = int(digits[0][:4]), int(digits[0][4:6]), int(digits[0][6:8])
    elif len(digits) >= 3:
        y, m, d = int(digits[0]), int(digits[1]), int(digits[2])
    elif len(digits) == 2:
        y, m, d = int(digits[0]), int(digits[1]), 15
    else:
        return False
    try:
        dt = date(y, m, d)
    except ValueError:
        return False
    return ho_start <= dt <= ho_end


def _redact_string(
    value: str,
    ctx: ToolContext,
    *,
    is_free_text: bool,
    path: str,
    hits: list[str],
) -> tuple[str, int]:
    """按 profile 对单个字符串做 G5 脱敏。"""
    count = 0
    out = value

    if ctx.profile == "research":
        for pat in (DATE_ISO_RE, DATE_COMPACT_RE, DATE_CN_RE):
            out, n = pat.subn("[date]", out)
            count += n
        out, n = STOCK_CODE_RE.subn("[code]", out)
        count += n
    elif ctx.profile == "internal":
        ho_start, ho_end = ctx.split.holdout_start, ctx.split.holdout_end
        for pat in (DATE_ISO_RE, DATE_COMPACT_RE, DATE_CN_RE):

            def _repl(m: re.Match[str]) -> str:
                nonlocal count
                if _date_in_holdout(m.group(0), ho_start, ho_end):
                    count += 1
                    return "[date]"
                return m.group(0)

            out = pat.sub(_repl, out)
    # ops profile：FORWARD 与运维日期/股票代码允许保留（tools-and-mcp.md §3.2）

    if count > 0 and not is_free_text:
        hits.append(path)
    return out, count


def _is_denied_key(key: str, profile: str) -> bool:
    if profile == "internal":
        return False
    low = key.lower()
    if low in DENY_KEYS:
        return True
    return any(low.startswith(pref) for pref in DENY_KEY_PREFIXES)


def _redact_node(
    node: Any,
    ctx: ToolContext,
    *,
    free_text_fields: frozenset[str],
    path: str,
    hits: list[str],
) -> tuple[Any, int]:
    if isinstance(node, dict):
        if ctx.profile != "internal" and node.get("window") == "HOLDOUT":
            hits.append(f"{path}.window=HOLDOUT")
            return None, 1
        total = 0
        out_dict: dict[str, Any] = {}
        for k, v in node.items():
            key_s = str(k)
            child_path = f"{path}.{key_s}" if path else key_s
            if _is_denied_key(key_s, ctx.profile):
                total += 1
                hits.append(child_path)
                continue
            child_val, n = _redact_node(
                v,
                ctx,
                free_text_fields=free_text_fields,
                path=child_path,
                hits=hits,
            )
            out_dict[key_s] = child_val
            total += n
        return out_dict, total

    if isinstance(node, list):
        total = 0
        out_list: list[Any] = []
        for idx, item in enumerate(node):
            child_val, n = _redact_node(
                item,
                ctx,
                free_text_fields=free_text_fields,
                path=f"{path}[{idx}]",
                hits=hits,
            )
            total += n
            if child_val is not None or item is None:
                out_list.append(child_val)
        return out_list, total

    if isinstance(node, str):
        leaf = path.rsplit(".", maxsplit=1)[-1].split("[", maxsplit=1)[0] if path else ""
        return _redact_string(
            node,
            ctx,
            is_free_text=(leaf in free_text_fields),
            path=path,
            hits=hits,
        )

    return node, 0


def redact(
    result: ToolResult,
    ctx: ToolContext,
    *,
    free_text_fields: frozenset[str] = frozenset(),
) -> ToolResult:
    """护栏 G5：在返回前统一脱敏成功数据、警告和错误消息（含失败路径）。"""
    hits: list[str] = []
    total_redactions = 0

    new_data = result.data
    if new_data is not None:
        new_data, n = _redact_node(new_data, ctx, free_text_fields=free_text_fields, path="data", hits=hits)
        total_redactions += n

    new_warnings: list[str] = []
    for idx, w in enumerate(result.warnings):
        rw, n = _redact_string(w, ctx, is_free_text=True, path=f"warnings[{idx}]", hits=hits)
        new_warnings.append(rw)
        total_redactions += n

    new_error = result.error
    if new_error is not None:
        msg, n1 = _redact_string(new_error.message, ctx, is_free_text=True, path="error.message", hits=hits)
        details, n2 = _redact_node(
            new_error.details,
            ctx,
            free_text_fields=frozenset({"message", "detail", "reason", "note"}),
            path="error.details",
            hits=hits,
        )
        total_redactions += n1 + n2
        new_error = new_error.model_copy(
            update={"message": msg, "details": details if isinstance(details, dict) else {}}
        )

    if hits and ctx.strict_redaction and result.ok:
        raise RedactionViolation(
            f"结构化输出字段命中脱敏规则（程序 bug）：{', '.join(hits[:5])}",
            details={"fields": hits[:10]},
        )

    meta = result.meta.model_copy(update={"redactions": result.meta.redactions + total_redactions})
    return result.model_copy(
        update={
            "data": new_data,
            "warnings": new_warnings,
            "error": new_error,
            "meta": meta,
        }
    )


def enforce_resource_limits(
    result: ToolResult,
    *,
    max_items: int | None = 100,
    max_text_bytes: int = 32_768,
) -> ToolResult:
    """护栏 G6：限制列表条目数与单文本字段最大字节数，超出时截断并标记 meta.truncated。"""
    if not result.ok or result.data is None:
        return result

    truncated = result.meta.truncated

    def _walk(node: Any) -> Any:
        nonlocal truncated
        if isinstance(node, dict):
            return {k: _walk(v) for k, v in node.items()}
        if isinstance(node, list):
            items = node
            if max_items is not None and len(items) > max_items:
                items = items[:max_items]
                truncated = True
            return [_walk(v) for v in items]
        if isinstance(node, str):
            raw = node.encode("utf-8")
            if len(raw) > max_text_bytes:
                truncated = True
                return raw[:max_text_bytes].decode("utf-8", errors="ignore")
            return node
        return node

    new_data = _walk(result.data)
    if truncated == result.meta.truncated:
        return result
    return result.model_copy(update={"data": new_data, "meta": result.meta.model_copy(update={"truncated": True})})


def mean_cs_spearman(df_a: pd.DataFrame, df_b: pd.DataFrame, dates: pd.DatetimeIndex, mask: pd.DataFrame) -> float:
    """仅在给定日期与可交易掩码上计算两张因子宽表的各期截面 Spearman 相关均值。"""
    a_arr = df_a.reindex(dates).where(mask).to_numpy(dtype=float)
    b_arr = df_b.reindex(dates).where(mask).to_numpy(dtype=float)
    corrs: list[float] = []
    for row_idx in range(a_arr.shape[0]):
        va = a_arr[row_idx]
        vb = b_arr[row_idx]
        valid = np.isfinite(va) & np.isfinite(vb)
        if int(valid.sum()) < 5:
            continue
        xa = va[valid]
        xb = vb[valid]
        if float(np.std(xa)) == 0.0 or float(np.std(xb)) == 0.0:
            continue
        r = float(spearmanr(xa, xb).statistic)
        if np.isfinite(r):
            corrs.append(r)
    return float(np.mean(corrs)) if corrs else 0.0


def verify_holdout_approval(
    ctx: ToolContext,
    *,
    approval_id: str,
    canonical_hash: str,
) -> ApprovalRecord:
    """G3 规则 1：校验审批存在、kind=holdout、status=approved、属于本 run 且候选被选中。"""
    rec = ctx.services.approval_reader.get(approval_id)
    if rec is None or rec.gate != "holdout" or rec.status != "approved" or rec.run_id != ctx.run_id:
        raise HoldoutViolation(
            "缺少有效的已批准 holdout 审批，或审批不属于当前研究 run",
            code=ToolErrorCode.HOLDOUT_NO_APPROVAL,
            details={"approval_id": approval_id},
        )
    cand_key = canonical_hash[:12]
    if cand_key not in rec.selected_candidate_keys:
        raise HoldoutViolation(
            f"候选 {cand_key} 不在审批 {approval_id} 的已选中列表中",
            code=ToolErrorCode.HOLDOUT_NOT_SELECTED,
            details={"approval_id": approval_id, "candidate_key": cand_key},
        )
    return rec


def check_holdout_evaluate_guards(
    ctx: ToolContext,
    *,
    approval_id: str,
    canonical_hash: str,
    expr: str,
    is_view: IsDataView,
) -> ApprovalRecord:
    """G3 规则 1–4：审批校验、全局哈希去重、IS 相关性去重（>0.95）与 run 级 holdout_limit。"""
    approval = verify_holdout_approval(ctx, approval_id=approval_id, canonical_hash=canonical_hash)
    ho_win_id = ctx.split.holdout_window_id

    # 规则 4：run 级 holdout 上限
    done_in_run = ctx.ledger.run_holdout_count(ctx.run_id)
    if done_in_run >= ctx.holdout_limit:
        raise HoldoutViolation(
            f"当前 run 已达到 holdout 次数上限（{done_in_run}/{ctx.holdout_limit}）",
            code=ToolErrorCode.HOLDOUT_LIMIT,
            details={"done": done_in_run, "limit": ctx.holdout_limit},
        )

    existing = ctx.ledger.holdout_records(ho_win_id, tool="holdout.evaluate")
    # 规则 2：同 holdout_window_id 全局哈希唯一
    for prev in existing:
        if prev.canonical_hash == canonical_hash:
            raise HoldoutViolation(
                "该表达式已在当前 holdout 窗口评估过（全局一次性约束）",
                code=ToolErrorCode.HOLDOUT_REUSED,
                details={"existing_trial_id": prev.trial_id, "canonical_hash": canonical_hash},
            )

    # 规则 3：仅使用 IS 数据计算与已测 holdout 表达式的相关性，绝对值 > threshold 则拒绝
    if existing:
        cand_df = evaluate(expr, is_view.fields)
        for prev in existing:
            prev_df = evaluate(prev.expr, is_view.fields)
            corr = mean_cs_spearman(cand_df, prev_df, is_view.signal_dates, is_view.tradable_mask)
            if abs(corr) > ctx.holdout_corr_threshold:
                raise HoldoutViolation(
                    f"该表达式与已测 holdout 试验 {prev.trial_id} 在 IS 上的相关性达 {abs(corr):.3f}，超过阈值",
                    code=ToolErrorCode.HOLDOUT_REUSED_CORR,
                    details={"matched_trial_id": prev.trial_id, "corr": round(corr, 6)},
                )

    return approval


def check_holdout_backtest_precondition(
    ctx: ToolContext,
    *,
    approval_id: str,
    canonical_hash: str,
) -> ApprovalRecord:
    """G3 规则 1 & 6：HOLDOUT 回测必须有已批准 holdout 审批，且同窗口已有 holdout.evaluate trial。"""
    approval = verify_holdout_approval(ctx, approval_id=approval_id, canonical_hash=canonical_hash)
    ho_win_id = ctx.split.holdout_window_id
    evaluated = ctx.ledger.holdout_records(ho_win_id, tool="holdout.evaluate")
    if not any(rec.canonical_hash == canonical_hash for rec in evaluated):
        raise HoldoutViolation(
            "当前 holdout 窗口尚未对该因子执行 holdout.evaluate，禁止直接执行 HOLDOUT 回测",
            code=ToolErrorCode.HOLDOUT_NOT_EVALUATED,
            details={"canonical_hash": canonical_hash, "holdout_window_id": ho_win_id},
        )
    return approval


def forbid_approval_action(action: str) -> None:
    """G4：工具层显式阻断任何审批决策尝试。"""
    raise ApprovalForbidden(f"工具层禁止执行审批动作：{action}")


class InMemorySessionLimiter:
    """护栏 G6：单会话每分钟频率上限与单并发计 trial 锁。"""

    def __init__(
        self,
        *,
        max_per_minute: int = 30,
        max_concurrent_trials: int = 1,
        time_fn: Callable[[], float] | None = None,
    ) -> None:
        self._max_per_minute = max_per_minute
        self._max_concurrent_trials = max_concurrent_trials
        self._time_fn = time_fn if time_fn is not None else time.monotonic
        self._lock = threading.Lock()
        self._calls: dict[str, deque[float]] = {}
        self._in_flight_trials: dict[str, int] = {}

    def acquire(self, *, session_id: str, counts_trial: bool) -> Callable[[], None]:
        now = self._time_fn()
        with self._lock:
            q = self._calls.setdefault(session_id, deque())
            cutoff = now - 60.0
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= self._max_per_minute:
                raise RateLimitExceeded(
                    f"会话调用频率超限（每分钟最多 {self._max_per_minute} 次）",
                    details={"session_id": session_id, "limit_per_min": self._max_per_minute},
                )
            if counts_trial:
                active = self._in_flight_trials.get(session_id, 0)
                if active >= self._max_concurrent_trials:
                    raise RateLimitExceeded(
                        f"会话并发计 trial 调用超限（同时最多 {self._max_concurrent_trials} 个）",
                        details={"session_id": session_id, "max_concurrent_trials": self._max_concurrent_trials},
                    )
                self._in_flight_trials[session_id] = active + 1
            q.append(now)

        released = False

        def _release() -> None:
            nonlocal released
            if released or not counts_trial:
                return
            released = True
            with self._lock:
                cur = self._in_flight_trials.get(session_id, 0)
                if cur <= 1:
                    self._in_flight_trials.pop(session_id, None)
                else:
                    self._in_flight_trials[session_id] = cur - 1

        return _release
