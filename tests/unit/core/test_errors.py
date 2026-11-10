import inspect
import pickle  # noqa: TID251  验证跨进程传递（multiprocessing / 进程池），不做持久化
from typing import Any

import pytest

from alphapilot.core.errors import (
    AlphaPilotError,
    ConfigError,
    DomainError,
    GuardrailError,
    InfraError,
    InvalidState,
    PipelineError,
    ProviderError,
    SealedWindowError,
    SourceUnavailable,
    SyntheticDataForbidden,
)


def test_hierarchy() -> None:
    assert issubclass(PipelineError, DomainError)
    assert issubclass(InvalidState, DomainError)
    assert issubclass(SyntheticDataForbidden, DomainError)
    assert issubclass(SealedWindowError, GuardrailError)
    assert issubclass(SourceUnavailable, InfraError)
    for cls in (ConfigError, DomainError, GuardrailError, InfraError, ProviderError):
        assert issubclass(cls, AlphaPilotError)


@pytest.mark.parametrize(
    ("cls", "expected"),
    [
        (AlphaPilotError, False),
        (ConfigError, False),
        (DomainError, False),
        (PipelineError, False),
        (InvalidState, False),
        (SyntheticDataForbidden, False),
        (GuardrailError, False),
        (SealedWindowError, False),
        (ProviderError, True),
        (InfraError, True),
        (SourceUnavailable, True),
    ],
)
def test_retryable_on_instance(cls: type[AlphaPilotError], expected: bool) -> None:
    # worker 读取的是实例上的 err.retryable，所以这里断言实例而不是类属性
    assert cls("m").retryable is expected


class _HTTPError(ProviderError):
    """示例：M3 的 llm 层按 HTTP 状态码在实例上决定能否重试。"""

    def __init__(self, status: int) -> None:
        super().__init__(f"HTTP {status}")
        self.status = status
        self.retryable = status in (429, 503)

    def __reduce__(self) -> tuple[Any, ...]:
        # 构造参数与 self.args 不对应，反序列化时按 status 重建，再恢复实例属性
        return (type(self), (self.status,), self.__dict__)


def test_retryable_overridable_per_instance() -> None:
    assert _HTTPError(429).retryable is True
    assert _HTTPError(400).retryable is False
    # 实例赋值不能影响类上的默认值
    assert ProviderError("m").retryable is True


def test_http_error_example_pickle_roundtrip() -> None:
    # 构造参数（status）与 self.args（消息）不对应，示例必须实现 __reduce__ 才能跨进程传递
    restored = pickle.loads(pickle.dumps(_HTTPError(429)))  # noqa: S301
    assert isinstance(restored, _HTTPError)
    assert str(restored) == "HTTP 429"
    assert restored.args == ("HTTP 429",)
    assert restored.status == 429
    assert restored.retryable is True


def test_pipeline_error_keeps_steps() -> None:
    err = PipelineError("数据未更新")
    assert str(err) == "数据未更新"
    assert err.steps == []


def test_pipeline_error_requires_message() -> None:
    param = inspect.signature(PipelineError).parameters["message"]
    assert param.default is inspect.Parameter.empty


def test_pipeline_error_steps_not_shared() -> None:
    a = PipelineError("a")
    b = PipelineError("b")
    a.steps.append("s1")
    assert b.steps == []
    assert a.steps is not b.steps


def test_pipeline_error_pickle_roundtrip() -> None:
    err = PipelineError("数据未更新")
    err.steps.append("s1")
    # 验证跨进程传递（multiprocessing / 进程池）；数据由本测试自己生成，不是不可信输入
    restored = pickle.loads(pickle.dumps(err))  # noqa: S301
    assert isinstance(restored, PipelineError)
    assert str(restored) == "数据未更新"
    assert restored.steps == ["s1"]
