"""应用配置（architecture.md §6.2、§7.1）。

来源优先级（高 → 低）：构造参数 > 环境变量 > .env > YAML（configs/*.yaml）> 代码默认值。
环境变量以 AP_ 开头，嵌套字段用 __ 分隔（如 AP_RESEARCH__BUDGET__TRIALS）。
密钥只能来自环境变量或 .env：YAML 中出现 is_secret_key 判定为密钥的键时启动失败。
"""

from functools import lru_cache
from pathlib import Path
from typing import Any, Literal, Self, override

import yaml
from pydantic import AliasChoices, Field, SecretStr, model_validator
from pydantic.fields import FieldInfo
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from alphapilot.core.errors import ConfigError
from alphapilot.core.redaction import is_secret_key

YAML_SECTIONS = ("strategy", "llm", "research", "universe")


def _reject_secrets(node: object, where: str) -> None:
    """递归检查 YAML 内容：出现密钥字段时抛 ConfigError。"""
    if isinstance(node, dict):
        for key, value in node.items():
            path = f"{where}.{key}"
            if is_secret_key(key):
                raise ConfigError(f"YAML 中不能出现密钥字段：{path}（密钥只能来自环境变量）")
            _reject_secrets(value, path)
    elif isinstance(node, list):
        for i, value in enumerate(node):
            _reject_secrets(value, f"{where}[{i}]")


class ConfigDirSource(PydanticBaseSettingsSource):
    """把 <config_dir>/{strategy,llm,research,universe}.yaml 读成同名配置段；文件不存在时跳过。"""

    def __init__(self, settings_cls: type[BaseSettings], config_dir: Path) -> None:
        super().__init__(settings_cls)
        self.config_dir = config_dir

    @override
    def get_field_value(self, field: FieldInfo, field_name: str) -> tuple[Any, str, bool]:
        return None, field_name, False

    @override
    def __call__(self) -> dict[str, Any]:
        sections: dict[str, Any] = {}
        for name in YAML_SECTIONS:
            path = self.config_dir / f"{name}.yaml"
            if path.exists():
                data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                _reject_secrets(data, path.name)
                sections[name] = data
        return sections


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="AP_",
        env_nested_delimiter="__",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    env: Literal["dev", "test", "prod"] = "dev"
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = "INFO"
    log_format: Literal["json", "console"] | None = None  # 为空时 dev 用 console，其余环境用 json
    lake_dir: Path = Path("data/lake")
    outputs_dir: Path = Path("outputs")
    config_dir: Path = Path("configs")
    offline: bool = False
    database_url: str = Field(
        default="postgresql+psycopg://ap:ap@localhost:5432/alphapilot",
        validation_alias=AliasChoices("AP_DATABASE_URL", "DATABASE_URL"),
    )
    tools_database_url: str | None = Field(
        default=None,
        validation_alias=AliasChoices("AP_TOOLS_DATABASE_URL", "TOOLS_DATABASE_URL"),
    )
    pg_pool_size: int = 10
    pg_max_overflow: int = 10

    # JWT 与 Cookie（仅从环境变量或 .env 注入；支持逗号分隔多密钥轮换 "v2:secret2,v1:secret1"）
    jwt_keys: SecretStr = Field(
        default=SecretStr("v1:alphapilot-dev-insecure-jwt-secret-change-in-prod-32bytes"),
        validation_alias=AliasChoices("AP_JWT_KEYS", "JWT_KEYS"),
    )
    access_token_ttl_s: int = 900  # 15 分钟
    refresh_token_ttl_s: int = 7 * 86400  # 7 天
    cookie_secure: bool = False  # 生产环境（HTTPS）设为 True
    cookie_samesite: Literal["lax", "strict", "none"] = "lax"
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    cors_origins: str = "http://localhost:5173,http://127.0.0.1:5173"

    # Worker 参数
    worker_concurrency: int = 4
    worker_grace_s: int = 25
    worker_poll_interval_s: float = 5.0
    worker_heartbeat_s: float = 10.0
    worker_health_host: str = "0.0.0.0"  # noqa: S104
    worker_health_port: int = 9101
    worker_health_max_lag_s: float = 30.0

    deepseek_api_key: SecretStr | None = Field(default=None, validation_alias="DEEPSEEK_API_KEY")
    anthropic_api_key: SecretStr | None = Field(default=None, validation_alias="ANTHROPIC_API_KEY")

    # configs/*.yaml 的原始配置段。core 不能 import 上层，所以由使用它们的层自己校验
    strategy: dict[str, Any] = Field(default_factory=dict)
    llm: dict[str, Any] = Field(default_factory=dict)
    research: dict[str, Any] = Field(default_factory=dict)
    universe: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _default_log_format(self) -> Self:
        if self.log_format is None:
            self.log_format = "console" if self.env == "dev" else "json"
        return self

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        # YAML 目录本身也可以由构造参数、环境变量或 .env 指定，所以要先确定它，再读 YAML（按优先级从低到高覆盖）
        config_dir = cls.model_fields["config_dir"].default
        for source in (dotenv_settings, env_settings, init_settings):
            config_dir = source().get("config_dir", config_dir)
        yaml_settings = ConfigDirSource(settings_cls, Path(config_dir))
        return init_settings, env_settings, dotenv_settings, file_secret_settings, yaml_settings


@lru_cache
def get_settings() -> Settings:
    """进程内只解析一次；测试中用 get_settings.cache_clear() 重置。"""
    return Settings()
