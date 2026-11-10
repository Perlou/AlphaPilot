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


def test_retryable_flags() -> None:
    assert InfraError.retryable is True
    assert SourceUnavailable.retryable is True
    assert ProviderError.retryable is True
    assert GuardrailError.retryable is False
    assert DomainError.retryable is False
    assert ConfigError.retryable is False


def test_pipeline_error_keeps_steps() -> None:
    err = PipelineError("数据未更新")
    assert str(err) == "数据未更新"
    assert err.steps == []
