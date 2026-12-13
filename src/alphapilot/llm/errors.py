"""LLM Router 与 Provider 错误类型（llm-router.md §3 & §10）。"""

from __future__ import annotations

from typing import Any

from alphapilot.core.errors import AlphaPilotError, GuardrailError, ProviderError


class LLMBudgetExceeded(GuardrailError):
    """LLM 美元预算超限（E_BUDGET_LLM），不触发回退。"""

    def __init__(self, message: str, *, details: dict[str, Any] | None = None) -> None:
        super().__init__(message, code="E_BUDGET_LLM", severity="block", details=details)


class LLMUnavailable(ProviderError):
    """回退链上所有模型均失败或不可用。"""

    def __init__(self, role: str, message: str = "", *, attempts: list[dict[str, Any]] | None = None) -> None:
        msg = message or f"角色 {role} 的所有候选模型均不可用"
        super().__init__(msg)
        self.role = role
        self.attempts: list[dict[str, Any]] = list(attempts) if attempts is not None else []


class LLMBadRequest(AlphaPilotError):
    """400 / 422 / 401 / 403 等请求本身错误（不触发回退）。"""

    retryable: bool = False

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class LLMCacheMiss(ProviderError):
    """readonly 缓存模式下未命中缓存。"""

    retryable: bool = False

    def __init__(self, cache_key: str, *, provider: str = "", model: str = "") -> None:
        super().__init__(f"readonly 缓存未命中：{provider}:{model} ({cache_key[:12]})")
        self.cache_key = cache_key
        self.provider = provider
        self.model = model


class ProviderRateLimited(ProviderError):
    """HTTP 429 限流错误（可重试、随后回退）。"""

    retryable: bool = True

    def __init__(self, message: str = "rate limited", *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class ProviderServerError(ProviderError):
    """HTTP 5xx 服务端错误（可重试、随后回退）。"""

    retryable: bool = True

    def __init__(self, message: str = "server error", *, status_code: int = 500) -> None:
        super().__init__(message)
        self.status_code = status_code


class ProviderTimeout(ProviderError):
    """请求超时错误（可重试、随后回退）。"""

    retryable: bool = True


class ProviderBadRequest(ProviderError):
    """HTTP 400 / 401 / 403 / 422（不回退，映射为 LLMBadRequest）。"""

    retryable: bool = False

    def __init__(self, message: str, *, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


class FakeScriptError(AlphaPilotError):
    """FakeLLM 脚本未匹配到调用或条目已耗尽。"""

    retryable: bool = False


class SimulatedCrash(BaseException):
    """测试专用：模拟 worker 进程被 SIGKILL 强杀（继承 BaseException 绕过节点通用 except）。"""
