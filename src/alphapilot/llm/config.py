"""LLM 配置解析与校验（llm-router.md §4）。"""

from __future__ import annotations

import os
from datetime import date
from pathlib import Path
from typing import Any, Literal

import structlog
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator

from alphapilot.core.errors import ConfigError
from alphapilot.llm.types import ModelRef, ThinkingCfg

logger = structlog.get_logger(__name__)


class CacheCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mode: Literal["readwrite", "readonly", "off"] = "readwrite"
    backend: Literal["db", "file"] = "file"
    file_dir: str = ".cache/llm"


class BudgetCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_usd: float = 0.50
    daily_usd: float = 5.00
    daily_tz: str = "Asia/Shanghai"
    report_reserve_usd: float = 0.05
    fallback_run_usd: float = 0.30
    warn_ratio: float = 0.80


class ProviderCfg(BaseModel):
    model_config = ConfigDict(extra="allow")

    sdk: Literal["openai", "anthropic", "fake"] | None = None
    base_url: str | None = None
    beta_base_url: str | None = None
    api_key_env: str | None = None
    api_key_literal: str | None = None
    proxy: str = "none"
    timeout_s: float = 180.0
    max_retries: int = 2
    script_dir: str | None = None


class PeakWindowCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    days: list[Literal["mon", "tue", "wed", "thu", "fri", "sat", "sun"]]
    start: str
    end: str


class PricingSchemeCfg(BaseModel):
    model_config = ConfigDict(extra="allow")

    tz: str = "UTC"
    peak_windows: list[PeakWindowCfg] = Field(default_factory=list)
    off_peak_on: str | None = None
    holiday_source: str = "calendar"
    holiday_overrides: list[str] = Field(default_factory=list)
    unknown_holiday_policy: Literal["peak", "off_peak"] = "peak"
    straddle_policy: Literal["peak_if_any", "start_only"] = "peak_if_any"


class ModelPricingCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    scheme: Literal["flat", "deepseek_peak"] = "flat"
    input: float = 0.0
    output: float | list[float] = 0.0
    cache_read: float = 0.0
    cache_write_5m: float = 0.0
    cache_hit: list[float] = Field(default_factory=lambda: [0.0, 0.0])
    cache_miss: list[float] = Field(default_factory=lambda: [0.0, 0.0])


class ModelCfg(BaseModel):
    model_config = ConfigDict(extra="allow")

    provider: str
    version: str | None = None
    context: int = 128_000
    max_output: int = 8192
    features: list[str] = Field(default_factory=list)
    release_date: date | None = None
    knowledge_cutoff: date | None = None
    cutoff_source: str = "unknown"
    pricing: ModelPricingCfg = Field(default_factory=ModelPricingCfg)

    def effective_cutoff(self) -> date | None:
        """官方未公布知识截止日时，保守取 release_date（spec §5.5 / agents.md §7）。"""
        return self.knowledge_cutoff or self.release_date


class AliasCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target: str
    warn: bool = True


class ToolLoopCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    max_steps: int = 6
    degrade: str | None = None


class RoleCfg(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chain: list[str]
    thinking: ThinkingCfg = Field(default_factory=ThinkingCfg)
    temperature: float | None = None
    max_tokens: int = 4096
    est_output_tokens: int = 1000
    structured: Literal["auto", "json_object", "strict_tool", "native"] = "auto"
    tool_loop: ToolLoopCfg | None = None

    @field_validator("thinking", mode="before")
    @classmethod
    def _normalize_thinking_effort(cls, value: Any) -> Any:
        if isinstance(value, dict) and value.get("effort") in ("medium", "xhigh"):
            return {**value, "effort": "high"}
        return value


class LLMConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: int = 1
    cache: CacheCfg = Field(default_factory=CacheCfg)
    budget: BudgetCfg = Field(default_factory=BudgetCfg)
    providers: dict[str, ProviderCfg] = Field(default_factory=dict)
    pricing_schemes: dict[str, PricingSchemeCfg] = Field(default_factory=dict)
    models: dict[str, ModelCfg] = Field(default_factory=dict)
    aliases: dict[str, AliasCfg] = Field(default_factory=dict)
    forbidden_models: list[str] = Field(default_factory=lambda: ["deepseek-chat", "deepseek-reasoner"])
    roles: dict[str, RoleCfg] = Field(default_factory=dict)

    def resolve_model_id(self, raw_model: str) -> str:
        """校验禁用模型并按 aliases 重写遗留名。"""
        if raw_model in self.forbidden_models:
            raise ConfigError(f"禁止使用已下线的模型：{raw_model}（ADR-0008）")
        if raw_model in self.aliases:
            alias = self.aliases[raw_model]
            if alias.warn:
                logger.warning("llm_model_alias_rewritten", legacy=raw_model, target=alias.target)
            target = alias.target
            if target in self.forbidden_models:
                raise ConfigError(f"别名 {raw_model} 指向被禁用的模型：{target}")
            return target
        return raw_model

    def resolve_ref(self, raw_ref: str) -> ModelRef:
        ref = ModelRef.parse(raw_ref)
        model_id = self.resolve_model_id(ref.model)
        if model_id not in self.models:
            raise ConfigError(f"未知模型：{model_id}（来自引用 {raw_ref!r}）")
        mcfg = self.models[model_id]
        if mcfg.provider != ref.provider:
            raise ConfigError(f"模型 {model_id} 属于 {mcfg.provider}，与引用中的 {ref.provider} 不一致")
        return ModelRef(provider=ref.provider, model=model_id)

    def validate_all(
        self,
        *,
        env: dict[str, str] | None = None,
        offline: bool | None = None,
        filter_missing_keys: bool = True,
    ) -> LLMConfig:
        """校验禁用模型、别名重写、按环境变量剔除无密钥 provider 与离线缓存模式。"""
        eff_env = env if env is not None else dict(os.environ)
        is_offline = offline if offline is not None else (eff_env.get("AP_OFFLINE") == "1")

        # 1. 检查 models 中是否误配禁用模型
        for mid in self.models:
            if mid in self.forbidden_models:
                raise ConfigError(f"configs/llm.yaml 包含被禁用的模型：{mid}（ADR-0008）")

        # 2. 解析环境变量 AP_LLM_CACHE 与 AP_OFFLINE
        cache_mode = self.cache.mode
        env_cache = eff_env.get("AP_LLM_CACHE", "").strip()
        if env_cache in ("readwrite", "readonly", "off"):
            cache_mode = env_cache  # type: ignore[assignment]
        if is_offline:
            cache_mode = "readonly"

        # 3. 确定可用 provider（未设密钥环境变量的剔除并告警）
        missing_key_providers: set[str] = set()
        if filter_missing_keys:
            for pname, pcfg in self.providers.items():
                if pcfg.api_key_env and not eff_env.get(pcfg.api_key_env, "").strip():
                    missing_key_providers.add(pname)
                    logger.warning("llm_provider_missing_api_key", provider=pname, env=pcfg.api_key_env)

        # 4. 校验并重写每个 role 的 chain
        default_override = eff_env.get("AP_LLM_DEFAULT", "").strip()
        new_roles: dict[str, RoleCfg] = {}
        for rname, rcfg in self.roles.items():
            raw_chain = [default_override] if default_override else list(rcfg.chain)
            resolved_chain: list[str] = []
            for item in raw_chain:
                ref = self.resolve_ref(item)
                if filter_missing_keys and ref.provider in missing_key_providers and not default_override:
                    continue
                resolved_chain.append(str(ref))
            if not resolved_chain and not is_offline and filter_missing_keys:
                # 全部 provider 均缺密钥且非离线：保留提示或按需报错（允许单测显式跳过）
                logger.warning("llm_role_chain_empty_after_key_filter", role=rname)
            new_roles[rname] = rcfg.model_copy(update={"chain": resolved_chain})

        return self.model_copy(
            update={
                "cache": self.cache.model_copy(update={"mode": cache_mode}),
                "roles": new_roles,
            }
        )

    def knowledge_cutoff(self, model_id: str) -> date | None:
        resolved = self.resolve_model_id(model_id)
        mcfg = self.models.get(resolved)
        if mcfg is None:
            return None
        return mcfg.effective_cutoff()


def load_llm_config(
    raw: dict[str, Any] | Path | None = None,
    *,
    env: dict[str, str] | None = None,
    offline: bool | None = None,
    filter_missing_keys: bool = True,
) -> LLMConfig:
    """从字典或 YAML 文件加载并校验 LLMConfig。"""
    if isinstance(raw, Path):
        data = yaml.safe_load(raw.read_text(encoding="utf-8")) or {}
    elif isinstance(raw, dict):
        data = raw
    else:
        default_path = Path("configs/llm.yaml")
        data = yaml.safe_load(default_path.read_text(encoding="utf-8")) if default_path.exists() else {}
    cfg = LLMConfig.model_validate(data)
    return cfg.validate_all(env=env, offline=offline, filter_missing_keys=filter_missing_keys)
