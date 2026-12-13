"""Agents 公共基础设施包。"""

from __future__ import annotations

from alphapilot.agents.common.context import ContextBuilder, ContextLeakError, assert_no_leak, sanitize_goal
from alphapilot.agents.common.deps import CancelToken, InMemoryCancelToken, NeverCancel, NodeDeps, RunCancelled
from alphapilot.agents.common.evidence import (
    Contamination,
    EvidenceLevel,
    HoldoutVerdict,
    compute_max_cutoff,
    evidence_level,
    holdout_verdict,
    holm_adjust,
)
from alphapilot.agents.common.faithfulness import (
    NEGATIVE_OUTCOMES,
    NEGATIVE_SENTENCE,
    FaithfulnessIssue,
    RenderResult,
    check_faithfulness,
    render_fallback_report,
    render_report,
)
from alphapilot.agents.common.placeholders import PLACEHOLDER_RE, FactStore, format_value

__all__ = [
    "NEGATIVE_OUTCOMES",
    "NEGATIVE_SENTENCE",
    "PLACEHOLDER_RE",
    "CancelToken",
    "Contamination",
    "ContextBuilder",
    "ContextLeakError",
    "EvidenceLevel",
    "FactStore",
    "FaithfulnessIssue",
    "HoldoutVerdict",
    "InMemoryCancelToken",
    "NeverCancel",
    "NodeDeps",
    "RenderResult",
    "RunCancelled",
    "assert_no_leak",
    "check_faithfulness",
    "compute_max_cutoff",
    "evidence_level",
    "format_value",
    "holdout_verdict",
    "holm_adjust",
    "render_fallback_report",
    "render_report",
    "sanitize_goal",
]
