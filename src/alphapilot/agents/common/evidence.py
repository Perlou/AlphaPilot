"""证据等级、污染标签与 Holdout 判定计算（agents.md §6.4 & §7）。"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import date, datetime
from typing import Literal

from alphapilot.core.clock import CN_TZ
from alphapilot.llm.config import LLMConfig

EvidenceLevel = Literal["IS", "PSEUDO_OOS", "TRUE_OOS"]
Contamination = Literal["n/a", "full", "partial", "none", "unknown"]
HoldoutVerdict = Literal["consistent", "weak", "reversed"]


def compute_max_cutoff(
    distinct_models: Sequence[str],
    cfg: LLMConfig,
    *,
    run_kind: Literal["research", "interactive"] = "research",
    cutoff_override: date | None = None,
) -> date | None:
    """按 agents.md §7 计算本 run 涉及模型的最晚知识截止日。

    外部 MCP（interactive）、无成功调用模型或任意模型截止日未知时返回 None（按未知/最保守处理）。
    """
    if run_kind == "interactive":
        return None
    if not distinct_models:
        return cutoff_override
    cutoffs: list[date | None] = []
    for mid in distinct_models:
        if mid == "scripted" and cutoff_override is not None:
            cutoffs.append(cutoff_override)
        else:
            cutoffs.append(cfg.knowledge_cutoff(mid))
    if not cutoffs or any(c is None for c in cutoffs):
        return None
    valid = [c for c in cutoffs if c is not None]
    return max(valid)


def evidence_level(  # noqa: PLR0911
    window: Literal["IS", "HOLDOUT", "FORWARD"],
    w_start: date,
    w_end: date,
    *,
    max_cutoff: date | None,
    approved_at: datetime | None,
    split_data_end: date,
) -> tuple[EvidenceLevel, Contamination]:
    """计算 (evidence_level, contamination)，完整覆盖 agents.md §7 全部分支。"""
    if window == "IS":
        return "IS", "n/a"

    if window == "HOLDOUT":
        if max_cutoff is None:
            return "PSEUDO_OOS", "unknown"
        if w_end <= max_cutoff:
            return "PSEUDO_OOS", "full"
        if w_start <= max_cutoff < w_end:
            return "PSEUDO_OOS", "partial"
        return "PSEUDO_OOS", "none"

    # FORWARD 分支
    approved_cn = approved_at.astimezone(CN_TZ).date() if approved_at is not None else None
    after_approval = approved_cn is not None and w_start > approved_cn and w_start > split_data_end
    after_cutoff = True if max_cutoff is None else (w_start > max_cutoff)
    if after_approval and after_cutoff:
        return "TRUE_OOS", "none"
    return "PSEUDO_OOS", "partial"


def holm_adjust(pvalues: Sequence[float]) -> list[float]:
    """Holm-Bonferroni 逐步校正（纯 Python 实现，避免 agents 层直接 import quant/，遵守 R6）。"""
    m = len(pvalues)
    if m == 0:
        return []
    indexed = sorted(enumerate(pvalues), key=lambda kv: kv[1])
    adjusted = [1.0] * m
    running_max = 0.0
    for rank, (orig_idx, p) in enumerate(indexed):
        val = min(1.0, max(0.0, float(p)) * (m - rank))
        running_max = max(running_max, val)
        adjusted[orig_idx] = running_max
    return adjusted


def holdout_verdict(is_ic: float, ho_ic: float, ho_p_holm: float, *, alpha: float = 0.05) -> HoldoutVerdict:
    """确定性 holdout 判定（agents.md §6.4）：同号显著 consistent，同号不显著 weak，异号 reversed。"""
    same_sign = (is_ic > 0 and ho_ic > 0) or (is_ic < 0 and ho_ic < 0)
    if not same_sign:
        return "reversed"
    if ho_p_holm < alpha:
        return "consistent"
    return "weak"
