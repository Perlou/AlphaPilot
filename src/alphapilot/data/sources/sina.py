"""新浪财经数据源（经 AkShare；唯一合法的股票等比后复权因子来源 R1）。"""

import time
from collections.abc import Callable
from datetime import date
from typing import Any

import pandas as pd

from alphapilot.data.sources.base import (
    OfflineError,
    SourceError,
    exchange_prefix,
    finalize_ohlcv,
    is_offline_env,
    normalize_date_str,
    retry,
)


def _default_akshare() -> Any:
    import akshare as ak

    return ak


class SinaSource:
    """新浪财经不复权日线与等比后复权因子数据源。"""

    name: str = "sina"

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
            raise OfflineError("AP_OFFLINE=1：禁止访问新浪接口")
        if self._ak is None:
            self._ak = _default_akshare()
        return self._ak

    def fetch_daily(self, symbol: str, start: date, end: date) -> pd.DataFrame:
        """获取新浪不复权股票日线（新浪成交量单位已是股）。"""
        ak = self._akshare()
        prefixed = f"{exchange_prefix(symbol)}{symbol}"
        s_str, e_str = normalize_date_str(start), normalize_date_str(end)

        def _call() -> pd.DataFrame:
            self._throttle()
            raw = ak.stock_zh_a_daily(symbol=prefixed, start_date=s_str, end_date=e_str, adjust="")
            if raw is None or raw.empty:
                raise SourceError(f"新浪日线返回空数据：{symbol}")
            cols = [c for c in ("date", "open", "high", "low", "close", "volume", "amount") if c in raw.columns]
            return finalize_ohlcv(raw[cols], symbol=symbol)

        return retry(_call, max_retries=self.max_retries, sleep=self._sleep)

    def fetch_adj_factor(self, symbol: str) -> pd.DataFrame:
        """获取新浪等比后复权因子阶梯序列，列为 [adj_factor]，索引为 datetime64[ns] date。"""
        ak = self._akshare()
        prefixed = f"{exchange_prefix(symbol)}{symbol}"

        def _call() -> pd.DataFrame:
            self._throttle()
            raw = ak.stock_zh_a_daily(symbol=prefixed, adjust="hfq-factor")
            if raw is None or raw.empty:
                raise SourceError(f"新浪复权因子返回空数据：{symbol}")
            df = raw.rename(columns={"hfq_factor": "adj_factor"})
            if "date" not in df.columns or "adj_factor" not in df.columns:
                raise SourceError(f"新浪复权因子列缺失：{list(df.columns)}")
            out = pd.DataFrame(
                {
                    "date": pd.to_datetime(df["date"]).astype("datetime64[ns]"),
                    "adj_factor": pd.to_numeric(df["adj_factor"], errors="coerce").astype(float),
                }
            )
            out = out.dropna(subset=["date", "adj_factor"]).drop_duplicates("date", keep="last")
            out = out.sort_values("date").set_index("date")
            out["symbol"] = symbol
            return out

        return retry(_call, max_retries=self.max_retries, sleep=self._sleep)

    def fetch_index(self, code: str, start: date, end: date) -> pd.DataFrame:
        """获取新浪指数日线。"""
        ak = self._akshare()
        prefix = "sz" if code.startswith("399") else "sh"
        s_ts, e_ts = pd.Timestamp(start), pd.Timestamp(end)

        def _call() -> pd.DataFrame:
            self._throttle()
            raw = ak.stock_zh_index_daily(symbol=f"{prefix}{code}")
            if raw is None or raw.empty:
                raise SourceError(f"新浪指数返回空数据：{code}")
            cols = [c for c in ("date", "open", "high", "low", "close", "volume", "amount") if c in raw.columns]
            out = finalize_ohlcv(raw[cols], symbol=code)
            return out.loc[s_ts:e_ts]

        return retry(_call, max_retries=self.max_retries, sleep=self._sleep)
