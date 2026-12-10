"""异常层级（architecture.md §7.4）。

各层只抛自己这一层的异常，由上一层转换：工具层把 GuardrailError 转成 ToolResult（M2），
worker 按 retryable 决定是否重试（M4），CLI 把异常映射为退出码（api.md §6）。
"""

from typing import Any, Literal


class AlphaPilotError(Exception):
    """所有业务异常的根类型。

    跨进程传递（multiprocessing、进程池、M4 的 worker）依赖 pickle：BaseException
    反序列化时调用 cls(*self.args)。所以子类的构造参数必须与 self.args 一一对应，
    否则要实现 __reduce__；新增的构造参数必须有默认值。要按情况计算 retryable 时，
    在 __init__ 中赋值，不要用只读 property，否则 mypy 会报覆盖可写属性。
    """

    retryable: bool = False  # 普通属性：子类可在实例上按情况覆盖（例如按 HTTP 状态码）


class ConfigError(AlphaPilotError):
    """配置非法，进程应在启动阶段失败。"""


class DomainError(AlphaPilotError):
    """内核层（quant、data、trading、pipeline）的业务错误。"""


class PipelineError(DomainError):
    """流水线校验失败：中止，不生成半成品指令。steps 保存失败时的步骤记录。"""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.steps: list[Any] = []  # pipeline.StepLog 列表；core 不能依赖上层，所以这里用 Any


class InvalidState(DomainError):
    """状态前提不满足，例如对账没有通过就尝试恢复交易。"""


class SyntheticDataForbidden(DomainError):
    """合成数据不能用于这个操作（例如 promote、forward 流水线）。"""


class GuardrailError(AlphaPilotError):
    """护栏或预算问题。CLI 退出码 5（api.md §6、tools-and-mcp.md §4.2）。"""

    def __init__(
        self,
        message: str,
        *,
        code: str = "E_GUARDRAIL",
        severity: Literal["block", "warn"] = "block",
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code: str = code
        self.severity: Literal["block", "warn"] = severity
        self.details: dict[str, Any] = dict(details) if details is not None else {}


class SealedWindowError(GuardrailError):
    """请求区间与封存窗口（HOLDOUT、RESERVED）重叠，且没有获得授权（spec §5.7）。"""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, code="E_DATA_CUTOFF", severity="block", details=details)


class ProviderError(AlphaPilotError):
    """LLM 提供方错误，默认可以重试。"""

    retryable: bool = True


class InfraError(AlphaPilotError):
    """数据库、数据源等基础设施错误，默认可以重试。"""

    retryable: bool = True


class SourceUnavailable(InfraError):
    """数据源不可用：网络失败、离线模式、返回空数据。"""
