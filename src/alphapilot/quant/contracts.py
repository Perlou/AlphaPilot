"""层间接口（Protocol）与数据契约（迁移自 mini_quant/contracts.py）。

承载 FactorPanelLike Protocol，保证 quant 零依赖 data。
"""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from enum import StrEnum
from typing import Any, Protocol, runtime_checkable

import numpy as np
import pandas as pd

from alphapilot.core.errors import PipelineError

FactorFrame = pd.DataFrame
ScoreSeries = pd.Series
WeightSeries = pd.Series


class OrderReason(StrEnum):
    """调仓指令原因枚举（替代 qtc 中的中文字符串，便于程序化判断）。"""

    REBALANCE = "rebalance"
    EXIT = "exit"
    ENTRY = "entry"
    TRIM = "trim"


@runtime_checkable
class FactorPanelLike(Protocol):
    """宽表面板的结构化协议：让 quant 零依赖 data.panel.FactorPanel（architecture.md §5.2 L0 / R1）。"""

    @property
    def dates(self) -> pd.DatetimeIndex: ...

    @property
    def codes(self) -> pd.Index: ...

    @property
    def open(self) -> pd.DataFrame: ...

    @property
    def high(self) -> pd.DataFrame: ...

    @property
    def low(self) -> pd.DataFrame: ...

    @property
    def close(self) -> pd.DataFrame: ...

    @property
    def volume(self) -> pd.DataFrame: ...

    @property
    def amount(self) -> pd.DataFrame: ...

    @property
    def adj_factor(self) -> pd.DataFrame: ...

    @property
    def adj_open(self) -> pd.DataFrame: ...

    @property
    def adj_close(self) -> pd.DataFrame: ...

    @property
    def daily_ret(self) -> pd.DataFrame: ...

    @property
    def turnover(self) -> pd.DataFrame: ...

    @property
    def mcap(self) -> pd.DataFrame: ...

    @property
    def total_mcap(self) -> pd.DataFrame: ...

    @property
    def info(self) -> pd.DataFrame: ...

    @property
    def fin(self) -> pd.DataFrame: ...

    @property
    def bench(self) -> pd.DataFrame: ...

    @property
    def is_synthetic(self) -> bool: ...


@dataclass(frozen=True)
class RebalanceOrder:
    """一条调仓指令（股数已按交易所规则取整）。"""

    symbol: str
    side: str  # "BUY" | "SELL"
    volume: int
    ref_price: float
    current_shares: int
    target_shares: int
    target_weight: float
    est_value: float
    est_fee: float
    reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@runtime_checkable
class DataSource(Protocol):
    """数据层接口：更新数据并提供行情宽表。"""

    def update(self, end: str) -> pd.Timestamp: ...

    def load_prices(self, start: str, end: str) -> pd.DataFrame: ...


@runtime_checkable
class PanelDataSourceLike(DataSource, Protocol):
    """面板数据源结构化协议：让 quant.factors / quant.research 零依赖 data.panel。"""

    @property
    def panel(self) -> FactorPanelLike: ...

    @property
    def is_synthetic(self) -> bool: ...

    @property
    def calendar(self) -> pd.DatetimeIndex: ...

    @property
    def codes(self) -> pd.Index: ...

    def rebalance_dates(self, start: str | None = None, end: str | None = None) -> pd.DatetimeIndex: ...

    def tradable(self, dates: pd.DatetimeIndex) -> dict[str, pd.DataFrame]: ...

    def sellable(self, dates: pd.DatetimeIndex) -> pd.DataFrame: ...

    def period_returns(self, dates: pd.DatetimeIndex) -> pd.DataFrame: ...

    def bench_returns(self, dates: pd.DatetimeIndex, name: str = "hs300") -> pd.Series: ...

    def ew_universe_returns(self, dates: pd.DatetimeIndex) -> pd.Series: ...

    def price_at(self, dt: Any) -> pd.Series: ...

    def next_trading_day(self, dt: Any) -> pd.Timestamp: ...

    def adv_amount(self, dt: Any, window: int = 20) -> pd.Series: ...

    def daily_vol(self, dt: Any, window: int = 60) -> pd.Series: ...


@runtime_checkable
class FactorEngine(Protocol):
    """因子层接口：计算某日截面的预处理后因子。"""

    def compute(self, date: Any) -> FactorFrame: ...


@runtime_checkable
class Model(Protocol):
    """模型层接口：截面打分模型。"""

    def fit(self, x: FactorFrame, y: pd.Series) -> "Model": ...

    def predict(self, x: FactorFrame) -> ScoreSeries: ...


@runtime_checkable
class PortfolioConstructor(Protocol):
    """组合层接口：预测分数 → 目标权重。"""

    def target_weights(self, scores: ScoreSeries, current: WeightSeries) -> WeightSeries: ...


@runtime_checkable
class OrderPlanner(Protocol):
    """组合层接口：目标权重 → 调仓指令（取整、先卖后买）。"""

    def plan(
        self,
        target: WeightSeries,
        current_shares: pd.Series,
        prices: pd.Series,
        capital: float,
    ) -> list[RebalanceOrder]: ...


@runtime_checkable
class Executor(Protocol):
    """执行层接口：执行调仓指令，返回执行报告。"""

    def execute(self, orders: list[RebalanceOrder], market: dict[str, Any]) -> object: ...


def check(cond: bool, msg: str) -> None:
    """断言流水线条件，不满足时抛 PipelineError。"""
    if not cond:
        raise PipelineError(msg)


def validate_factor_frame(x: FactorFrame, min_coverage: float = 0.8) -> None:
    check(isinstance(x, pd.DataFrame) and not x.empty, "因子矩阵为空")
    check(x.index.is_unique, "因子矩阵的股票代码有重复")
    values = x.to_numpy(dtype=float)
    check(bool(not np.isinf(values).any()), "因子矩阵含 inf")
    coverage = x.notna().mean()
    worst = str(coverage.idxmin())
    min_cov = float(coverage.min())
    check(min_cov >= min_coverage, f"因子缺失率过高：{worst} 覆盖率 {min_cov:.0%} < {min_coverage:.0%}")


def validate_scores(scores: ScoreSeries, min_names: int) -> None:
    s = scores.dropna()
    check(len(s) >= min_names, f"有效分数只有 {len(s)} 个，少于选股数 {min_names}")
    check(bool(np.isfinite(s.to_numpy(dtype=float)).all()), "预测分数含 inf")
    check(float(s.std()) > 0.0, "预测分数无区分度（标准差为 0），模型可能异常")


def validate_weights(w: WeightSeries, max_weight: float, tol: float = 1e-6) -> None:
    check(len(w) > 0, "目标权重为空")
    check(bool((w >= -tol).all()), "出现负权重（本策略只做多）")
    w_sum = float(w.sum())
    check(abs(w_sum - 1.0) < tol, f"目标权重之和为 {w_sum:.6f}，不为 1")
    w_max = float(w.max())
    check(w_max <= max_weight + tol, f"单票权重 {w_max:.2%} 超过上限 {max_weight:.2%}")


def validate_orders(
    orders: list[RebalanceOrder],
    lot_ok: Callable[[RebalanceOrder], bool],
    cash: float,
    tol: float = 1e-6,
) -> None:
    """检验调仓指令合法性：无重复标的、先卖后买、交易单位合规、资金充足。"""
    symbols = [o.symbol for o in orders]
    check(len(symbols) == len(set(symbols)), "同一标的出现多条指令")
    sides = [o.side for o in orders]
    check(sides == sorted(sides, key=lambda s: s != "SELL"), "指令未按先卖后买排序")
    bad = [o.symbol for o in orders if o.volume <= 0 or not lot_ok(o)]
    check(not bad, f"股数不符合交易单位规则：{bad[:5]}")
    sell_cash = sum(o.est_value - o.est_fee for o in orders if o.side == "SELL")
    buy_cash = sum(o.est_value + o.est_fee for o in orders if o.side == "BUY")
    check(buy_cash <= cash + sell_cash + tol, f"资金不足：买入需 {buy_cash:,.0f}，可用 {cash + sell_cash:,.0f}")
