"""数据源抽象、错误类型、代码前缀与通用重试工具。"""

import os
import time
from collections.abc import Callable
from datetime import date, datetime
from typing import Literal, Protocol

import pandas as pd

from alphapilot.core.errors import SourceUnavailable

DAILY_COLUMNS: tuple[str, ...] = ("symbol", "date", "open", "high", "low", "close", "volume", "amount")


class SourceError(SourceUnavailable):
    """数据源读取失败。"""


class OfflineError(SourceError):
    """AP_OFFLINE=1 模式下禁止联网访问外部数据源。"""

    retryable: bool = False


class DailyBarSource(Protocol):
    """不复权日线行情数据源接口。"""

    name: str

    def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame: ...


class AdjFactorSource(Protocol):
    """后复权因子数据源接口（阶梯序列）。"""

    def fetch_adj_factor(self, symbol: str) -> pd.DataFrame: ...


class IndexSource(Protocol):
    """指数日线数据源接口。"""

    def fetch_index(self, code: str, start: date, end: date) -> pd.DataFrame: ...


class UniverseSource(Protocol):
    """指数成分股数据源接口。"""

    def fetch_constituents(self, index_code: str) -> pd.DataFrame: ...


class CalendarSource(Protocol):
    """交易日历数据源接口。"""

    def fetch_calendar(self) -> pd.DatetimeIndex: ...


def is_offline_env() -> bool:
    """检查 AP_OFFLINE=1 是否开启。"""
    return os.getenv("AP_OFFLINE", "0") == "1"


def normalize_date_str(value: date | datetime | pd.Timestamp | str) -> str:
    """将日期规范化为 YYYYMMDD 字符串。"""
    if isinstance(value, pd.Timestamp):
        return value.strftime("%Y%m%d")
    if isinstance(value, datetime):
        return value.strftime("%Y%m%d")
    if isinstance(value, date):
        return value.strftime("%Y%m%d")
    return pd.Timestamp(value).strftime("%Y%m%d")


def to_date(value: date | datetime | pd.Timestamp | str) -> date:
    """将输入统一转换为标准 date。"""
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return pd.Timestamp(value).date()


def exchange_prefix(symbol: str) -> Literal["sh", "sz", "bj"]:
    """根据 6 位股票代码返回交易所小写前缀（修复 K1：92/8/4 开头归属北交所 bj）。"""
    code = symbol.split(".", 1)[0].strip()
    if code.startswith(("92", "8", "4")):
        return "bj"
    if code.startswith(("6", "900")):
        return "sh"
    if code.startswith(("0", "2", "3")):
        return "sz"
    raise ValueError(f"无法识别股票代码的交易所前缀：{symbol!r}")


def retry[T](
    fn: Callable[[], T],
    *,
    max_retries: int = 3,
    base_delay: float = 1.0,
    sleep: Callable[[float], None] = time.sleep,
) -> T:
    """指数退避重试包装器（最多执行 max_retries 次）。"""
    if max_retries < 1:
        raise ValueError("max_retries 必须 >= 1")
    last_exc: Exception | None = None
    for attempt in range(max_retries):
        try:
            return fn()
        except OfflineError:
            raise
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < max_retries:
                sleep(base_delay * (2**attempt))
    if last_exc is None:
        raise RuntimeError("retry 未捕获异常且未返回结果")
    raise last_exc


def finalize_ohlcv(df: pd.DataFrame, *, symbol: str | None = None) -> pd.DataFrame:
    """规范化日线 DataFrame：datetime64[ns] 索引、按日期升序去重、数值列转 float64。"""
    out = df.copy()
    if "date" in out.columns:
        out["date"] = pd.to_datetime(out["date"]).astype("datetime64[ns]")
        out = out.set_index("date")
    else:
        out.index = pd.to_datetime(out.index).astype("datetime64[ns]")
        out.index.name = "date"
    out = out[~out.index.duplicated(keep="last")].sort_index()
    for col in ("open", "high", "low", "close", "volume", "amount"):
        if col in out.columns:
            out[col] = pd.to_numeric(out[col], errors="coerce").astype(float)
    if symbol is not None:
        out["symbol"] = symbol
    return out
