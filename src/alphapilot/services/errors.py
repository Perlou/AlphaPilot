"""应用服务层异常体系：统一映射到 RFC 9457 application/problem+json（api.md §1.3）。"""

from __future__ import annotations

from typing import Any

from alphapilot.core.errors import AlphaPilotError


class ServiceError(AlphaPilotError):
    """带 HTTP 状态码与 problem type slug 的服务层业务错误。"""

    def __init__(
        self,
        detail: str,
        *,
        status: int = 400,
        error_type: str = "bad-request",
        title: str = "请求错误",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status = status
        self.error_type = error_type
        self.title = title
        self.extra: dict[str, Any] = dict(extra) if extra is not None else {}


class UnauthorizedError(ServiceError):
    def __init__(self, detail: str = "认证失败或凭据已过期", *, error_type: str = "unauthorized") -> None:
        super().__init__(detail, status=401, error_type=error_type, title="未认证")


class ForbiddenError(ServiceError):
    def __init__(self, detail: str = "当前权限不足", *, error_type: str = "forbidden") -> None:
        super().__init__(detail, status=403, error_type=error_type, title="禁止访问")


class NotFoundError(ServiceError):
    def __init__(self, detail: str = "资源不存在", *, error_type: str = "not-found") -> None:
        super().__init__(detail, status=404, error_type=error_type, title="资源未找到")


class ConflictError(ServiceError):
    def __init__(
        self,
        detail: str = "资源状态冲突",
        *,
        error_type: str = "conflict",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail, status=409, error_type=error_type, title="状态冲突", extra=extra)


class PreconditionRequiredError(ServiceError):
    def __init__(self, detail: str = "缺少 If-Match 版本头") -> None:
        super().__init__(detail, status=428, error_type="precondition-required", title="缺少前置条件")


class PreconditionFailedError(ServiceError):
    def __init__(self, detail: str = "资源版本已变化，请刷新后重试") -> None:
        super().__init__(detail, status=412, error_type="precondition-failed", title="乐观锁冲突")


class ValidationServiceError(ServiceError):
    def __init__(
        self,
        detail: str,
        *,
        error_type: str = "validation-error",
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(detail, status=422, error_type=error_type, title="参数校验失败", extra=extra)
