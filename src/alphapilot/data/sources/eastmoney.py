"""东方财富数据源（经 AkShare，R1：股票日线只允许不复权；R16：成交量手转股 ×100）。"""

import time
from collections.abc import Callable
from datetime import date
from typing import Any, Literal

import pandas as pd

from alphapilot.data.sources.base import (
    OfflineError,
    SourceError,
    finalize_ohlcv,
    is_offline_env,
    normalize_date_str,
    retry,
)


def _default_akshare() -> Any:
    import akshare as ak

    return ak


class EastmoneySource:
    """东方财富行情与指数数据源。"""

    name: str = "eastmoney"

    def __init__(
        self,
        *,
        request_interval: float = 0.5,
        max_retries: int = 3,
        offline: bool | None = None,
        ak_module: Any | None = None,
        sleep: Callable[[float], None] = time.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.request_interval = request_interval
        self.max_retries = max_retries
        self._offline = offline
        self._ak = ak_module
        self._sleep = sleep
        self._monotonic = monotonic
        self._last_call: float = 0.0

    def _is_offline(self) -> bool:
        return is_offline_env() if self._offline is None else self._offline

    def _throttle(self) -> None:
        if self.request_interval <= 0:
            return
        now = self._monotonic()
        elapsed = now - self._last_call
        if self._last_call > 0 and elapsed < self.request_interval:
            self._sleep(self.request_interval - elapsed)
        self._last_call = self._monotonic()

    def _akshare(self) -> Any:
        if self._is_offline():
            raise OfflineError("AP_OFFLINE=1：禁止访问东方财富接口")
        if self._ak is None:
            self._ak = _default_akshare()
        return self._ak

    def fetch_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        adjust: Literal[""] = "",
    ) -> pd.DataFrame:
        """获取不复权股票日线。R1：东财 qfq/hfq 为加减法复权，除息日收益失真，显式禁止。"""
        if adjust != "":
            raise ValueError(
                f"EastmoneySource.fetch_daily 禁止使用东财复权参数 adjust={adjust!r}"
                "（R1：股票收益只用新浪等比后复权因子）"
            )
        ak = self._akshare()
        s_str, e_str = normalize_date_str(start), normalize_date_str(end)

        def _call() -> pd.DataFrame:
            self._throttle()
            raw = ak.stock_zh_a_hist(
                symbol=symbol,
                period="daily",
                start_date=s_str,
                end_date=e_str,
                adjust="",
            )
            if raw is None or raw.empty:
                raise SourceError(f"东财日线返回空数据：{symbol}")
            df = raw.rename(
                columns={
                    "日期": "date",
                    "开盘": "open",
                    "最高": "high",
                    "最低": "low",
                    "收盘": "close",
                    "成交量": "volume",
                    "成交额": "amount",
                }
            )
            cols = [c for c in ("date", "open", "high", "low", "close", "volume", "amount") if c in df.columns]
            out = finalize_ohlcv(df[cols], symbol=symbol)
            # R16：东财成交量单位为“手”，统一转为“股”
            if "volume" in out.columns:
                out["volume"] = out["volume"] * 100.0
            return out

        return retry(_call, max_retries=self.max_retries, sleep=self._sleep)

    def fetch_index(self, code: str, start: date, end: date) -> pd.DataFrame:
        """获取指数日线。"""
        ak = self._akshare()
        s_str, e_str = normalize_date_str(start), normalize_date_str(end)

        def _call() -> pd.DataFrame:
            self._throttle()
            raw = ak.index_zh_a_hist(symbol=code, period="daily", start_date=s_str, end_date=e_str)
            if raw is None or raw.empty:
                raise SourceError(f"东财指数返回空数据：{code}")
            df = raw.rename(
                columns={
                    "日期": "date",
                    "开盘": "open",
                    "最高": "high",
                    "最低": "low",
                    "收盘": "close",
                    "成交量": "volume",
                    "成交额": "amount",
                }
            )
            cols = [c for c in ("date", "open", "high", "low", "close", "volume", "amount") if c in df.columns]
            return finalize_ohlcv(df[cols], symbol=code)

        return retry(_call, max_retries=self.max_retries, sleep=self._sleep)

    def fetch_etf_daily(
        self,
        symbol: str,
        start: date,
        end: date,
        adjust: Literal["", "hfq"] = "",
    ) -> pd.DataFrame:
        """获取场内 ETF 日线（不复权；hfq 仅用于 R2 的分红拆分事件日修正）。"""
        if adjust not in ("", "hfq"):
            raise ValueError(f"ETF 仅支持 adjust='' 或 'hfq'，收到：{adjust!r}")
        ak = self._akshare()
        s_str, e_str = normalize_date_str(start), normalize_date_str(end)

        def _call() -> pd.DataFrame:
            self._throttle()
            raw = ak.fund_etf_hist_em(
                symbol=symbol,
                period="daily",
                start_date=s_str,
                end_date=e_str,
                adjust=adjust,
            )
            if raw is None or raw.empty:
                raise SourceError(f"东财 ETF 返回空数据：{symbol}")
            df = raw.rename(
                columns={
                    "日期": "date",
                    "开盘": "open",
                    "最高": "high",
                    "最低": "low",
                    "收盘": "close",
                    "成交量": "volume",
                    "成交额": "amount",
                }
            )
            cols = [c for c in ("date", "open", "high", "low", "close", "volume", "amount") if c in df.columns]
            out = finalize_ohlcv(df[cols], symbol=symbol)
            if "volume" in out.columns:
                out["volume"] = out["volume"] * 100.0
            return out

        return retry(_call, max_retries=self.max_retries, sleep=self._sleep)

    def fetch_constituents(self, index_code: str) -> pd.DataFrame:
        """获取指数当前成分股列表（如 000300 沪深 300）。"""
        ak = self._akshare()

        def _call() -> pd.DataFrame:
            self._throttle()
            raw = ak.index_stock_cons_csindex(symbol=index_code)
            if raw is None or raw.empty:
                raise SourceError(f"东财指数成分股返回空数据：{index_code}")
            return pd.DataFrame(raw)

        return retry(_call, max_retries=self.max_retries, sleep=self._sleep)
