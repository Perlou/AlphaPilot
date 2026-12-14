"""AlphaPilot 评测套件（testing-and-evals.md §8、ROADMAP M7）。"""

from alphapilot.evals.datasets import PlantedDataset, null_panel, planted_panel
from alphapilot.evals.metrics import (
    CaseResult,
    EvalSummary,
    EvalThresholds,
    VariantSummary,
    check_thresholds,
    clopper_pearson_upper,
    render_eval_markdown,
    wilson_ci,
)
from alphapilot.evals.runner import EvalApprover, run_eval_suite

__all__ = [
    "CaseResult",
    "EvalApprover",
    "EvalSummary",
    "EvalThresholds",
    "PlantedDataset",
    "VariantSummary",
    "check_thresholds",
    "clopper_pearson_upper",
    "null_panel",
    "planted_panel",
    "render_eval_markdown",
    "run_eval_suite",
    "wilson_ci",
]
