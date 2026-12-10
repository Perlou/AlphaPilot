"""工具层错误码与 GuardrailError 子类层级（tools-and-mcp.md §4.2–§4.3）。"""

from __future__ import annotations

from typing import Any, Literal

from alphapilot.core.errors import AlphaPilotError, GuardrailError


class ToolErrorCode:
    """工具层全部标准错误码（tools-and-mcp.md §4.3）。"""

    # 护栏错误
    BUDGET_TRIALS = "E_BUDGET_TRIALS"
    BUDGET_DAILY = "E_BUDGET_DAILY"
    BUDGET_KEY = "E_BUDGET_KEY"
    BUDGET_LLM = "E_BUDGET_LLM"
    DATA_CUTOFF = "E_DATA_CUTOFF"
    HOLDOUT_NO_APPROVAL = "E_HOLDOUT_NO_APPROVAL"
    HOLDOUT_NOT_SELECTED = "E_HOLDOUT_NOT_SELECTED"
    HOLDOUT_NOT_EVALUATED = "E_HOLDOUT_NOT_EVALUATED"
    HOLDOUT_REUSED = "E_HOLDOUT_REUSED"
    HOLDOUT_REUSED_CORR = "E_HOLDOUT_REUSED_CORR"
    HOLDOUT_LIMIT = "E_HOLDOUT_LIMIT"
    APPROVAL_FORBIDDEN = "E_APPROVAL_FORBIDDEN"
    PROFILE_FORBIDDEN = "E_PROFILE_FORBIDDEN"
    REDACTION = "E_REDACTION"
    SNAPSHOT_MISMATCH = "E_SNAPSHOT_MISMATCH"
    # 资源 / 输入 / 系统错误
    RATE_LIMITED = "E_RATE_LIMITED"
    INVALID_PARAMS = "E_INVALID_PARAMS"
    DSL_INVALID = "E_DSL_INVALID"
    NOT_FOUND = "E_NOT_FOUND"
    CONFLICT = "E_CONFLICT"
    TIMEOUT = "E_TIMEOUT"
    RESOURCE_LIMIT = "E_RESOURCE_LIMIT"
    INTERNAL = "E_INTERNAL"


RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        ToolErrorCode.BUDGET_DAILY,
        ToolErrorCode.BUDGET_KEY,
        ToolErrorCode.RATE_LIMITED,
        ToolErrorCode.INVALID_PARAMS,
        ToolErrorCode.DSL_INVALID,
        ToolErrorCode.TIMEOUT,
        ToolErrorCode.INTERNAL,
    }
)


class BudgetExceeded(GuardrailError):
    """预算耗尽：run / 项目日 / API key / LLM 预算超限（G2）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = ToolErrorCode.BUDGET_TRIALS,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, severity="block", details=details)
        self.retryable = code in (ToolErrorCode.BUDGET_DAILY, ToolErrorCode.BUDGET_KEY)


class HoldoutViolation(GuardrailError):
    """Holdout 一次性与审批前置约束违规（G3）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = ToolErrorCode.HOLDOUT_NO_APPROVAL,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, severity="block", details=details)


class DataCutoffViolation(GuardrailError):
    """数据截止越界或快照不一致（G1）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = ToolErrorCode.DATA_CUTOFF,
        severity: Literal["block", "warn"] = "block",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=code, severity=severity, details=details)


class ApprovalForbidden(GuardrailError):
    """试图通过工具执行审批操作（G4）。"""

    def __init__(
        self,
        message: str = "工具禁止执行审批操作",
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=ToolErrorCode.APPROVAL_FORBIDDEN, severity="block", details=details)


class ProfileForbidden(GuardrailError):
    """调用的工具不在当前 profile 白名单中。"""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=ToolErrorCode.PROFILE_FORBIDDEN, severity="block", details=details)


class RedactionViolation(GuardrailError):
    """结构化输出字段命中脱敏规则（测试环境下暴露程序 bug，G5）。"""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=ToolErrorCode.REDACTION, severity="block", details=details)


class RateLimitExceeded(GuardrailError):
    """会话并发或每分钟频率超限（G6）。"""

    def __init__(
        self,
        message: str,
        *,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message, code=ToolErrorCode.RATE_LIMITED, severity="block", details=details)
        self.retryable = True


class ToolFailure(AlphaPilotError):
    """非护栏类的工具失败（`call_or_raise` 抛出）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = ToolErrorCode.INTERNAL,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.details: dict[str, Any] = dict(details) if details is not None else {}


GUARDRAIL_ERROR_MAP: dict[str, type[GuardrailError]] = {
    ToolErrorCode.BUDGET_TRIALS: BudgetExceeded,
    ToolErrorCode.BUDGET_DAILY: BudgetExceeded,
    ToolErrorCode.BUDGET_KEY: BudgetExceeded,
    ToolErrorCode.BUDGET_LLM: BudgetExceeded,
    ToolErrorCode.DATA_CUTOFF: DataCutoffViolation,
    ToolErrorCode.SNAPSHOT_MISMATCH: DataCutoffViolation,
    ToolErrorCode.HOLDOUT_NO_APPROVAL: HoldoutViolation,
    ToolErrorCode.HOLDOUT_NOT_SELECTED: HoldoutViolation,
    ToolErrorCode.HOLDOUT_NOT_EVALUATED: HoldoutViolation,
    ToolErrorCode.HOLDOUT_REUSED: HoldoutViolation,
    ToolErrorCode.HOLDOUT_REUSED_CORR: HoldoutViolation,
    ToolErrorCode.HOLDOUT_LIMIT: HoldoutViolation,
    ToolErrorCode.APPROVAL_FORBIDDEN: ApprovalForbidden,
    ToolErrorCode.PROFILE_FORBIDDEN: ProfileForbidden,
    ToolErrorCode.REDACTION: RedactionViolation,
    ToolErrorCode.RATE_LIMITED: RateLimitExceeded,
}
