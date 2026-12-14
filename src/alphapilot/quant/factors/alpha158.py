"""Alpha158 代表性基线因子库（24 因子子集，ROADMAP M7、spec §11）。

全部因子以纯 DSL 表达式定义并经 `compile_to_factor` 编译注册，用于：
1. 研究阶段评估新发掘因子相对经典量价基线的相关性与新颖度；
2. 评测套件与基线多因子策略对照。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from alphapilot.quant.dsl.compile import compile_to_factor
from alphapilot.quant.factors.registry import FactorRegistry, FactorSpec


@dataclass(frozen=True)
class Alpha158Def:
    """单条 Alpha158 基线因子定义。"""

    name: str
    family: str
    expr: str
    description: str


# 24 个经典 Alpha158 子集（覆盖 K 线形态、动量/反转、均线偏离、波动率、量价协同与换手流动性）
ALPHA158_DEFS: Final[tuple[Alpha158Def, ...]] = (
    # 1. K 线形态（KBAR）
    Alpha158Def("a158_kmid", "reversal", "(close - open) / (open + 1e-8)", "日内实体涨跌幅"),
    Alpha158Def("a158_klen", "volatility", "(high - low) / (open + 1e-8)", "日内振幅"),
    Alpha158Def("a158_kup", "reversal", "(high - close) / (high - low + 1e-8)", "上影线相对振幅占比"),
    Alpha158Def("a158_klow", "reversal", "(close - low) / (high - low + 1e-8)", "收盘在日内振幅中的位置"),
    # 2. 动量与短期反转（ROC）
    Alpha158Def("a158_roc_5", "reversal", "-ts_sum(ret, 5)", "5 日短期反转"),
    Alpha158Def("a158_roc_10", "reversal", "-ts_sum(ret, 10)", "10 日反转"),
    Alpha158Def("a158_roc_20", "momentum", "ts_sum(ret, 20)", "20 日动量"),
    Alpha158Def("a158_roc_60", "momentum", "ts_sum(ret, 60)", "60 日中期动量"),
    # 3. 均线偏离（MA）
    Alpha158Def("a158_ma_5", "reversal", "-(close / (ts_mean(close, 5) + 1e-8) - 1)", "5 日均线偏离反转"),
    Alpha158Def("a158_ma_10", "reversal", "-(close / (ts_mean(close, 10) + 1e-8) - 1)", "10 日均线偏离反转"),
    Alpha158Def("a158_ma_20", "momentum", "close / (ts_mean(close, 20) + 1e-8) - 1", "20 日均线偏离"),
    Alpha158Def("a158_ma_60", "momentum", "close / (ts_mean(close, 60) + 1e-8) - 1", "60 日均线偏离"),
    # 4. 波动率与极值位置（STD / MAX / MIN / RANK）
    Alpha158Def("a158_std_5", "volatility", "-ts_std(ret, 5)", "5 日低波动"),
    Alpha158Def("a158_std_20", "volatility", "-ts_std(ret, 20)", "20 日低波动"),
    Alpha158Def("a158_std_60", "volatility", "-ts_std(ret, 60)", "60 日低波动"),
    Alpha158Def("a158_max_20", "momentum", "close / (ts_max(high, 20) + 1e-8)", "收盘相对 20 日高点位置"),
    Alpha158Def("a158_min_20", "momentum", "close / (ts_min(low, 20) + 1e-8)", "收盘相对 20 日低点弹性"),
    Alpha158Def("a158_rank_20", "momentum", "ts_rank(close, 20)", "20 日收盘时序分位"),
    # 5. 成交量、换手与量价协同（VMA / VSTD / CORR / VWAP）
    Alpha158Def("a158_vma_5", "liquidity", "-volume / (ts_mean(volume, 5) + 1e-8)", "5 日相对放量取负"),
    Alpha158Def("a158_vma_20", "liquidity", "-volume / (ts_mean(volume, 20) + 1e-8)", "20 日相对放量取负"),
    Alpha158Def("a158_turn_20", "liquidity", "-ts_mean(turnover, 20)", "20 日低换手"),
    Alpha158Def("a158_turn_std_20", "liquidity", "-ts_std(turnover, 20)", "20 日换手率稳定性"),
    Alpha158Def("a158_corr_cv_20", "liquidity", "-corr(close, log(volume + 1), 20)", "20 日量价相关取负"),
    Alpha158Def("a158_vwap_bias", "reversal", "-(close / (vwap + 1e-8) - 1)", "收盘相对 VWAP 偏离反转"),
)


def alpha158_specs() -> list[FactorSpec]:
    """将全部 24 个 Alpha158 基线定义编译为 `FactorSpec` 列表。"""
    return [
        compile_to_factor(
            d.expr,
            name=d.name,
            family=d.family,
            description=d.description,
        )
        for d in ALPHA158_DEFS
    ]


def register_alpha158(registry: FactorRegistry, *, overwrite: bool = False) -> list[str]:
    """将 Alpha158 基线因子子集注册到指定 `FactorRegistry`，返回注册的因子名列表。"""
    names: list[str] = []
    for spec in alpha158_specs():
        registry.add(spec, overwrite=overwrite)
        names.append(spec.name)
    return names


__all__ = [
    "ALPHA158_DEFS",
    "Alpha158Def",
    "alpha158_specs",
    "register_alpha158",
]
