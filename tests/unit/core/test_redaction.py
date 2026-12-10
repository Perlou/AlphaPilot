import pytest

from alphapilot.core.redaction import is_secret_key


@pytest.mark.parametrize(
    "name",
    [
        "api_key",
        "deepseek_api_key",
        "DEEPSEEK_API_KEY",
        "apiKey",
        "x-api-key",
        "apikey",
        "key",
        "jwt_keys",
        "AP_JWT_KEYS",
        "api_keys",
        "client_secret",
        "client_secrets",
        "password",
        "passwords",
        "passwd",
        "password_hash",
        "auth_token",
        "accessToken",
        "access-token",
        "Authorization",
        "credentials",
    ],
)
def test_secret_names(name: str) -> None:
    assert is_secret_key(name)


@pytest.mark.parametrize(
    "name",
    [
        "max_tokens",
        "input_tokens",
        "output_tokens",
        "keyword",
        "monkey",
        "api_key_env",
        "api_key_id",
        "api_key_literal",
        "idempotency_key",
        "unique_key",
        "selected_candidate_keys",
        "candidate_key",
        "canonical_hash",
        "token_count",
        2026,
        "_record",
        "event",
    ],
)
def test_ordinary_names(name: object) -> None:
    assert not is_secret_key(name)
