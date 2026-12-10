"""判断一个字段名是否像密钥（settings 的 YAML 检查和 logging 的脱敏共用）。

按单词匹配，而不是子串：max_tokens、api_key_id 不是密钥，子串匹配会误伤它们。
宁可多挡一些：*_key / *_keys 默认算密钥，明确不是密钥的名字列在 _NOT_SECRET 中。
"""

import re
from typing import Final

_SECRET_WORDS: Final = frozenset(
    {
        "apikey",
        "apikeys",
        "authorization",
        "credential",
        "credentials",
        "passwd",
        "passwds",
        "password",
        "passwords",
        "pwd",
        "secret",
        "secrets",
        "token",
    }
)
_EXACT_OR_SUFFIX_SECRETS: Final = frozenset({"password_hash"})
_NOT_SECRET: Final = frozenset(
    {
        "cache_key",
        "cache_keys",
        "candidate_key",
        "candidate_keys",
        "idempotency_key",
        "idempotency_keys",
        "partition_key",
        "partition_keys",
        "primary_key",
        "primary_keys",
        "selected_candidate_keys",
        "sort_key",
        "sort_keys",
        "unique_key",
        "unique_keys",
    }
)
_CAMEL_BOUNDARY: Final = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_SEPARATORS: Final = re.compile(r"[^a-z0-9]+")


def is_secret_key(name: object) -> bool:
    normalized = _SEPARATORS.sub("_", _CAMEL_BOUNDARY.sub("_", str(name)).lower()).strip("_")
    if not normalized or normalized in _NOT_SECRET:
        return False
    if any(normalized == s or normalized.endswith(f"_{s}") for s in _EXACT_OR_SUFFIX_SECRETS):
        return True
    last_word = normalized.rsplit("_", 1)[-1]
    return last_word in {"key", "keys"} or last_word in _SECRET_WORDS
