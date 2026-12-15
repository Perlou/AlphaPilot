"""对外 ID：`<前缀>_<ULID>`（architecture.md §7.6）。

ULID 用 python-ulid 的默认生成器（严格单调），大写 Crockford base32，按时间可排序。
trial、factor、job 等自增 bigint 由数据库生成，不在这里。
"""

from typing import Literal, get_args

from ulid import ULID

IdPrefix = Literal["run", "apv", "bt", "snap", "usr", "sv", "pl", "ab"]
ID_PREFIXES: frozenset[str] = frozenset(get_args(IdPrefix))


def new_id(prefix: IdPrefix) -> str:
    """生成新 ID，例如 `run_01JCA3...`。"""
    if prefix not in ID_PREFIXES:
        raise ValueError(f"未知的 ID 前缀：{prefix!r}")
    return f"{prefix}_{ULID()}"


def id_prefix(value: str) -> str:
    """取出 ID 的前缀并校验格式；格式不对时抛 ValueError。"""
    prefix, sep, body = value.partition("_")
    if not sep or prefix not in ID_PREFIXES:
        raise ValueError(f"不是合法的 AlphaPilot ID：{value!r}")
    ULID.from_str(body)
    return prefix
