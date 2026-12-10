import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from alphapilot.core.errors import ConfigError
from alphapilot.core.settings import Settings, get_settings


@pytest.fixture
def clean_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """清掉 AP_* 等环境变量并切到空目录，避免读到开发者本机的 .env 和 configs/。"""
    for name in list(os.environ):
        if name.startswith("AP_") or name in {"DATABASE_URL", "DEEPSEEK_API_KEY", "ANTHROPIC_API_KEY"}:
            monkeypatch.delenv(name)
    monkeypatch.chdir(tmp_path)
    return tmp_path


@pytest.mark.usefixtures("clean_env")
def test_defaults() -> None:
    s = Settings()
    assert s.env == "dev"
    assert s.offline is False
    assert s.lake_dir == Path("data/lake")
    assert s.outputs_dir == Path("outputs")
    assert s.config_dir == Path("configs")
    assert s.database_url == "postgresql+psycopg://ap:ap@localhost:5432/alphapilot"
    assert s.log_format == "console"
    assert s.deepseek_api_key is None


@pytest.mark.usefixtures("clean_env")
def test_log_format_defaults_to_json_outside_dev(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AP_ENV", "prod")
    assert Settings().log_format == "json"


def test_source_priority(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 嵌套值用非 JSON 的字符串：环境变量的值可能先按 JSON 解析（"3" 会变成整数 3），
    # 用 from_xxx 这样的字符串，断言就不依赖这个细节
    configs = clean_env / "configs"
    configs.mkdir()
    (configs / "research.yaml").write_text("split: from_yaml\nbudget: {trials: 14}\n", encoding="utf-8")
    assert Settings().research == {"split": "from_yaml", "budget": {"trials": 14}}

    # .env 高于 YAML；嵌套字段与 YAML 深度合并，没有被覆盖的键保留
    (clean_env / ".env").write_text("AP_RESEARCH__SPLIT=from_dotenv\nAP_LAKE_DIR=/from/dotenv\n", encoding="utf-8")
    s = Settings()
    assert s.research == {"split": "from_dotenv", "budget": {"trials": 14}}
    assert s.lake_dir == Path("/from/dotenv")

    # 环境变量高于 .env
    monkeypatch.setenv("AP_RESEARCH__SPLIT", "from_env")
    monkeypatch.setenv("AP_LAKE_DIR", "/from/env")
    s = Settings()
    assert s.research == {"split": "from_env", "budget": {"trials": 14}}
    assert s.lake_dir == Path("/from/env")

    # 构造参数最高
    assert Settings(lake_dir=Path("/from/init")).lake_dir == Path("/from/init")


@pytest.mark.parametrize(
    "key", ["api_key", "deepseek_api_key", "jwt_keys", "client_secret", "password", "auth_token", "key"]
)
def test_yaml_with_secret_field_fails_at_startup(clean_env: Path, key: str) -> None:
    configs = clean_env / "configs"
    configs.mkdir()
    (configs / "llm.yaml").write_text(f"providers:\n  - deepseek:\n      {key}: abc\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="密钥"):
        Settings()


def test_yaml_allows_ordinary_keys(clean_env: Path) -> None:
    configs = clean_env / "configs"
    configs.mkdir()
    (configs / "llm.yaml").write_text("max_tokens: 4096\nkeyword: x\ncache: {ttl_hours: 24}\n", encoding="utf-8")
    assert Settings().llm == {"max_tokens": 4096, "keyword": "x", "cache": {"ttl_hours": 24}}


def test_config_dir_comes_from_env(clean_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    other = clean_env / "other"
    other.mkdir()
    (other / "universe.yaml").write_text("default: course_panel_v1\n", encoding="utf-8")
    monkeypatch.setenv("AP_CONFIG_DIR", str(other))
    assert Settings().universe == {"default": "course_panel_v1"}


def test_config_dir_comes_from_dotenv(clean_env: Path) -> None:
    other = clean_env / "other"
    other.mkdir()
    (other / "universe.yaml").write_text("default: course_panel_v1\n", encoding="utf-8")
    (clean_env / ".env").write_text(f"AP_CONFIG_DIR={other}\n", encoding="utf-8")
    s = Settings()
    assert s.config_dir == other
    assert s.universe == {"default": "course_panel_v1"}


@pytest.mark.usefixtures("clean_env")
def test_invalid_log_level_fails(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AP_LOG_LEVEL", "LOUD")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.usefixtures("clean_env")
def test_database_url_alias_prefers_ap_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DATABASE_URL", "postgresql://alias")
    assert Settings().database_url == "postgresql://alias"
    monkeypatch.setenv("AP_DATABASE_URL", "postgresql://prefixed")
    assert Settings().database_url == "postgresql://prefixed"


@pytest.mark.usefixtures("clean_env")
def test_secret_is_not_leaked_by_repr(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-very-secret")
    s = Settings()
    assert s.deepseek_api_key is not None
    assert s.deepseek_api_key.get_secret_value() == "sk-very-secret"
    assert "sk-very-secret" not in repr(s)


@pytest.mark.usefixtures("clean_env")
def test_get_settings_is_cached_until_cleared(monkeypatch: pytest.MonkeyPatch) -> None:
    first = get_settings()
    assert get_settings() is first
    monkeypatch.setenv("AP_LAKE_DIR", "/changed")
    assert get_settings().lake_dir == first.lake_dir
    get_settings.cache_clear()
    assert get_settings().lake_dir == Path("/changed")
