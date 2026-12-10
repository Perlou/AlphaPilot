"""A 股交易成本模型与历史印花税费率（迁移自 bt_core.py 与 factor_tools.py）。"""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Final

import pandas as pd

COMMISSION: Final[float] = 0.00025  # 佣金，买卖双边
SLIPPAGE: Final[float] = 0.001  # 冲击成本 / 滑点，买卖双边（中小盘口径）
STAMP_CUT_DATE: Final[date] = date(2023, 8, 28)  # 印花税减半日：0.1% → 0.05%（仅卖出）


def stamp_duty_rate_at(trade_date: date | datetime | pd.Timestamp | str) -> float:
    """按日期返回 A 股卖方印花税率：2023-08-28 前 0.1%，之后 0.05%。"""
    d = (
        trade_date.date()
        if isinstance(trade_date, (datetime, pd.Timestamp))
        else (trade_date if isinstance(trade_date, date) else pd.Timestamp(trade_date).date())
    )
    return 0.0005 if d >= STAMP_CUT_DATE else 0.001


@dataclass(frozen=True)
class CostModel:
    """A 股股票交易成本。slippage 为单边滑点比例：买入价上浮、卖出价下浮。"""

    commission_rate: float = 0.00025  # 佣金：双向
    min_commission: float = 5.0  # 单笔最低佣金（元）
    stamp_duty_rate: float = 0.0005  # 印花税：仅卖出（2023-08-28 起 0.05%）
    transfer_fee_rate: float = 0.00001  # 过户费：双向 0.001%
    slippage: float = 0.0005  # 单边滑点（5 bp）

    @classmethod
    def proportional(cls, rate: float) -> "CostModel":
        """简化成本：只有固定比例的单边费率，无最低佣金、无印花税、无滑点。"""
        return cls(commission_rate=rate, min_commission=0.0, stamp_duty_rate=0.0, transfer_fee_rate=0.0, slippage=0.0)

    @classmethod
    def zero(cls) -> "CostModel":
        return cls.proportional(0.0)

    def fees(
        self,
        value: float,
        is_sell: bool,
        *,
        as_of: date | datetime | pd.Timestamp | str | None = None,
    ) -> dict[str, float]:
        """计算一笔成交的显性费用明细（元）。传入 as_of 且模型启用印花税时按历史费率计算。"""
        if value <= 0.0:
            return {"commission": 0.0, "stamp_duty": 0.0, "transfer_fee": 0.0, "total": 0.0}
        commission = max(value * self.commission_rate, self.min_commission)
        stamp_rate = (
            stamp_duty_rate_at(as_of) if (as_of is not None and self.stamp_duty_rate > 0.0) else self.stamp_duty_rate
        )
        stamp = value * stamp_rate if is_sell else 0.0
        transfer = value * self.transfer_fee_rate
        return {
            "commission": commission,
            "stamp_duty": stamp,
            "transfer_fee": transfer,
            "total": commission + stamp + transfer,
        }

    def total(
        self,
        value: float,
        is_sell: bool,
        *,
        as_of: date | datetime | pd.Timestamp | str | None = None,
    ) -> float:
        return self.fees(value, is_sell, as_of=as_of)["total"]


def cost_rates(cost: CostModel, on: date | datetime | pd.Timestamp | str) -> tuple[float, float]:
    """返回单边比例费率 (buy_rate, sell_rate)：买入 = 佣金 + 过户费 + 滑点；卖出另加当日印花税率。"""
    buy = cost.commission_rate + cost.transfer_fee_rate + cost.slippage
    return buy, buy + stamp_duty_rate_at(on)
