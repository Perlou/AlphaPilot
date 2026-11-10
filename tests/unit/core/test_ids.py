import pytest

from alphapilot.core.ids import id_prefix, new_id


@pytest.mark.parametrize("prefix", ["run", "apv", "bt", "snap", "usr", "sv", "pl"])
def test_new_id_format(prefix: str) -> None:
    value = new_id(prefix)  # type: ignore[arg-type]
    assert value.startswith(f"{prefix}_")
    assert len(value) == len(prefix) + 1 + 26
    assert id_prefix(value) == prefix


def test_new_id_rejects_unknown_prefix() -> None:
    with pytest.raises(ValueError, match="未知的 ID 前缀"):
        new_id("xxx")  # type: ignore[arg-type]


def test_ids_are_strictly_increasing() -> None:
    ids = [new_id("run") for _ in range(1000)]
    assert ids == sorted(ids)
    assert len(set(ids)) == 1000


@pytest.mark.parametrize("bad", ["", "run", "run_", "foo_01ARZ3NDEKTSV4RRFFQ69G5FAV", "run_not-a-ulid"])
def test_id_prefix_rejects_malformed_values(bad: str) -> None:
    # 不同的非法输入由不同的地方报错（本模块或 python-ulid），消息不同，所以不匹配消息
    with pytest.raises(ValueError):  # noqa: PT011
        id_prefix(bad)
