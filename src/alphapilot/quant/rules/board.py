"""A 股板块规则：涨跌幅、最小交易单位、Decimal 四舍五入与涨跌停价（迁移自 bt_core.py）。"""

from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Final

import numpy as np
import pandas as pd

CHINEXT_20PCT_DATE: Final[date] = date(2020, 8, 24)  # 创业板注册制改革涨跌幅放宽到 20%
ST_RULE_CHANGE_DATE: Final[date] = date(2026, 7, 6)  # 沪深主板 ST/*ST 涨跌幅 5% → 10%


class Board(StrEnum):
    """A 股板块枚举。"""

    MAIN = "main"
    MAIN_ST = "main_st"
    CHINEXT = "chinext"
    STAR = "star"
    BSE = "bse"


@dataclass(frozen=True)
class BoardRule:
    """板块交易规则：涨跌幅、最小买入单位与递增步长。"""

    board: Board
    name: str
    limit_pct: float
    min_lot: int
    step: int


def _to_date(value: date | datetime | pd.Timestamp | str | None) -> date | None:
    if value is None:
        return None
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return pd.Timestamp(value).date()


def _strip_code(symbol: str) -> str:
    return symbol.split(".", 1)[0].strip()


def exchange_of(symbol: str) -> str:
    """根据 6 位股票代码返回交易所代码：SSE / SZSE / BSE（92/8/4 开头为北交所，修复 K1）。"""
    code = _strip_code(symbol)
    if code.startswith(("6", "900")):
        return "SSE"
    if code.startswith(("0", "2", "3")):
        return "SZSE"
    if code.startswith(("4", "8", "92")):
        return "BSE"
    raise ValueError(f"无法识别股票代码的交易所：{symbol!r}")


def board_of(symbol: str, *, is_st: bool = False) -> Board:
    """根据代码判断所属板块：创业板以 30 开头（含 300/301/302），科创板 688/689，北交所 4/8/92。"""
    code = _strip_code(symbol)
    if code.startswith(("688", "689")):
        return Board.STAR
    if code.startswith("30"):
        return Board.CHINEXT
    if code.startswith(("4", "8", "92")):
        return Board.BSE
    return Board.MAIN_ST if is_st else Board.MAIN


def board_rule(
    symbol: str,
    *,
    is_st: bool = False,
    trade_date: date | datetime | pd.Timestamp | str | None = None,
) -> BoardRule:
    """根据代码与日期返回板块交易规则。

    - 科创板（688/689）：±20%，单笔至少 200 股，超出按 1 股递增；
    - 创业板（30*，含 302）：2020-08-24 起 ±20%（此前 ±10%），100 股整数倍；
    - 北交所（4/8/92*）：±30%，至少 100 股，超出按 1 股递增；
    - 主板 ST/*ST：2026-07-06 前 ±5%，2026-07-06 起 ±10%，100 股整数倍；
    - 主板：±10%，100 股整数倍。
    """
    d = _to_date(trade_date)
    board = board_of(symbol, is_st=is_st)
    if board is Board.STAR:
        return BoardRule(Board.STAR, "科创板", 0.20, 200, 1)
    if board is Board.CHINEXT:
        lim = 0.10 if (d is not None and d < CHINEXT_20PCT_DATE) else 0.20
        return BoardRule(Board.CHINEXT, "创业板", lim, 100, 100)
    if board is Board.BSE:
        return BoardRule(Board.BSE, "北交所", 0.30, 100, 1)
    if board is Board.MAIN_ST:
        lim = 0.05 if (d is not None and d < ST_RULE_CHANGE_DATE) else 0.10
        return BoardRule(Board.MAIN_ST, "主板ST", lim, 100, 100)
    return BoardRule(Board.MAIN, "主板", 0.10, 100, 100)


def round_price(x: float, tick: str = "0.01") -> float:
    """按交易所规则四舍五入到最小变动价位（Decimal ROUND_HALF_UP，而非银行家舍入）。"""
    return float(Decimal(str(x)).quantize(Decimal(tick), rounding=ROUND_HALF_UP))


def limit_prices(pre_close: float, pct: float, tick: str = "0.01") -> tuple[float, float]:
    """涨停价、跌停价：前收盘 × (1 ± 涨跌幅)，用 Decimal ROUND_HALF_UP 精确到分。"""
    pc, p = Decimal(str(pre_close)), Decimal(str(pct))
    up = (pc * (Decimal(1) + p)).quantize(Decimal(tick), rounding=ROUND_HALF_UP)
    down = (pc * (Decimal(1) - p)).quantize(Decimal(tick), rounding=ROUND_HALF_UP)
    return float(up), float(down)


def round_lot_buy(shares: float, rule: BoardRule) -> int:
    """买入股数向下取整到合法数量。"""
    whole = int(np.floor(shares + 1e-9))
    if whole < rule.min_lot:
        return 0
    return rule.min_lot + (whole - rule.min_lot) // rule.step * rule.step


def is_valid_lot(symbol: str, volume: int, *, is_exit: bool = False) -> bool:
    """检查下单股数是否符合板块交易单位（清仓允许卖出不足一手的零股）。"""
    if volume <= 0:
        return False
    if is_exit:
        return True
    rule = board_rule(symbol)
    if volume < rule.min_lot:
        return False
    return (volume - rule.min_lot) % rule.step == 0
