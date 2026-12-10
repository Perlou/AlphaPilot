"""数据回退策略与合成数据标记（替代 qtc utils.data._load_with_fallback）。"""

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum

import pandas as pd
import structlog

from alphapilot.core.errors import SyntheticDataForbidden
from alphapilot.data.sources.base import OfflineError, SourceError

logger = structlog.get_logger(__name__)


class SyntheticPolicy(StrEnum):
    """合成数据回退策略（替代 QTC_FORCE_SYNTHETIC 与隐式离线降级）。"""

    AUTO = "auto"  # 所有真实源失败后回退合成（研究、CLI 默认）
    NEVER = "never"  # 失败即抛错（data.update、forward 流水线）
    FORCE = "force"  # 强制使用合成（用于测试降级路径）


def policy_from_env(default: SyntheticPolicy = SyntheticPolicy.AUTO) -> SyntheticPolicy:
    """从 AP_SYNTHETIC_FALLBACK 读取策略。"""
    raw = os.getenv("AP_SYNTHETIC_FALLBACK", "").strip().lower()
    if not raw:
        return default
    try:
        return SyntheticPolicy(raw)
    except ValueError as exc:
        raise ValueError(f"非法的 AP_SYNTHETIC_FALLBACK 取值：{raw!r}") from exc


@dataclass(frozen=True)
class FetchResult:
    """多源回退获取结果。"""

    frame: pd.DataFrame
    source: str  # "lake" | "eastmoney" | "sina" | "synthetic"
    synthetic: bool
    errors: tuple[str, ...] = ()


def is_synthetic(df: pd.DataFrame) -> bool:
    """判断 DataFrame 是否来自合成回退（R9：永不用 is_offline() 判断）。"""
    return bool(df.attrs.get("synthetic", False))


def mark_synthetic(df: pd.DataFrame, flag: bool) -> pd.DataFrame:
    """在 DataFrame.attrs 上显式写入 synthetic 标记。"""
    df.attrs["synthetic"] = bool(flag)
    return df


def fetch_with_fallback(
    fetchers: Sequence[tuple[str, Callable[[], pd.DataFrame]]],
    synth: Callable[[], pd.DataFrame] | None,
    *,
    label: str,
    policy: SyntheticPolicy = SyntheticPolicy.AUTO,
    offline: bool = False,
) -> FetchResult:
    """按顺序尝试真实数据源，失败后按 policy 决定是否回退到合成数据。"""
    if policy is SyntheticPolicy.FORCE:
        if synth is None:
            raise SourceError(f"{label}：策略为 force 但未提供合成生成器")
        df = mark_synthetic(synth(), True)
        logger.warning("data.synthetic_fallback", label=label, reason="policy=force")
        return FetchResult(frame=df, source="synthetic", synthetic=True, errors=())

    errors: list[str] = []
    if offline:
        errors.append("offline: AP_OFFLINE=1")
    else:
        for name, fn in fetchers:
            try:
                df = fn()
                if df is None or df.empty:
                    raise SourceError(f"{name} 返回空数据")
                mark_synthetic(df, False)
                return FetchResult(frame=df, source=name, synthetic=False, errors=tuple(errors))
            except Exception as exc:
                msg = f"{name}: {type(exc).__name__}: {str(exc)[:120]}"
                errors.append(msg)
                logger.warning("data.source_failed", label=label, source=name, error=msg)

    if policy is SyntheticPolicy.NEVER:
        if offline:
            raise OfflineError(f"{label}：离线模式且禁止合成回退")
        raise SyntheticDataForbidden(f"{label}：全部真实数据源失败且禁止合成回退（{'; '.join(errors)}）")

    if synth is None:
        if offline:
            raise OfflineError(f"{label}：离线模式且未提供合成生成器")
        raise SourceError(f"{label}：全部真实数据源失败（{'; '.join(errors)}）")

    df = mark_synthetic(synth(), True)
    logger.warning("data.synthetic_fallback", label=label, errors=errors)
    return FetchResult(frame=df, source="synthetic", synthetic=True, errors=tuple(errors))
