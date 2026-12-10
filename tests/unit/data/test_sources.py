"""测试 data.sources：代码前缀（K1）、重试、东财/新浪约束（R1/R16）、回退策略与合成一致性（R9）。"""

from datetime import date
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from alphapilot.core.errors import SyntheticDataForbidden
from alphapilot.data.sources import (
    EastmoneySource,
    OfflineError,
    SinaSource,
    SyntheticPolicy,
    exchange_prefix,
    fetch_with_fallback,
    is_synthetic,
    retry,
    synthetic_ohlcv,
)


@pytest.mark.parametrize(
    ("symbol", "expected"),
    [
        ("600519", "sh"),
        ("688981", "sh"),
        ("000001", "sz"),
        ("300750", "sz"),
        ("302132", "sz"),
        ("430047", "bj"),
        ("830799", "bj"),
        ("920001", "bj"),
    ],
)
def test_exchange_prefix_covers_bse_92(symbol: str, expected: str) -> None:
    assert exchange_prefix(symbol) == expected


def test_retry_exponential_backoff_and_success() -> None:
    sleeps: list[float] = []
    calls = 0

    def flaky() -> str:
        nonlocal calls
        calls += 1
        if calls < 3:
            raise RuntimeError("transient")
        return "ok"

    assert retry(flaky, max_retries=3, base_delay=0.5, sleep=sleeps.append) == "ok"
    assert sleeps == [0.5, 1.0]


def test_retry_does_not_retry_offline_error() -> None:
    calls = 0

    def offline_fn() -> str:
        nonlocal calls
        calls += 1
        raise OfflineError("offline")

    with pytest.raises(OfflineError):
        retry(offline_fn, max_retries=3, sleep=lambda _: None)
    assert calls == 1


def test_eastmoney_rejects_qfq_hfq_and_converts_hands_to_shares() -> None:
    fake_raw = pd.DataFrame(
        {
            "日期": ["2024-01-02", "2024-01-03"],
            "开盘": [10.0, 10.5],
            "最高": [10.8, 11.0],
            "最低": [9.9, 10.4],
            "收盘": [10.5, 10.9],
            "成交量": [1234.0, 2000.0],  # 东财单位：手
            "成交额": [1_300_000.0, 2_180_000.0],
        }
    )
    fake_ak = SimpleNamespace(stock_zh_a_hist=lambda **_: fake_raw)
    src = EastmoneySource(request_interval=0.0, offline=False, ak_module=fake_ak, sleep=lambda _: None)

    with pytest.raises(ValueError, match="R1"):
        src.fetch_daily("600519", date(2024, 1, 1), date(2024, 1, 5), adjust="qfq")  # type: ignore[arg-type]

    df = src.fetch_daily("600519", date(2024, 1, 1), date(2024, 1, 5))
    assert df["volume"].tolist() == [123400.0, 200000.0]
    assert df.index.dtype == np.dtype("datetime64[ns]")


def test_sina_fetch_adj_factor_and_offline_guard() -> None:
    fake_raw = pd.DataFrame({"date": ["2023-06-15", "2024-06-20"], "hfq_factor": [1.05, 1.12]})
    fake_ak = SimpleNamespace(stock_zh_a_daily=lambda **_: fake_raw)
    src = SinaSource(request_interval=0.0, offline=False, ak_module=fake_ak, sleep=lambda _: None)
    df = src.fetch_adj_factor("600519")
    assert list(df["adj_factor"]) == [1.05, 1.12]

    off_src = SinaSource(request_interval=0.0, offline=True, ak_module=fake_ak)
    with pytest.raises(OfflineError):
        off_src.fetch_adj_factor("600519")


def test_synthetic_ohlcv_window_consistent_and_marked() -> None:
    a = synthetic_ohlcv("600519", "2024-01-01", "2024-06-30")
    b = synthetic_ohlcv("600519", "2024-03-01", "2024-09-30")
    assert is_synthetic(a)
    assert is_synthetic(b)
    overlap = a.index.intersection(b.index)
    assert len(overlap) > 50
    pd.testing.assert_frame_equal(a.loc[overlap], b.loc[overlap])


def test_fetch_with_fallback_policies() -> None:
    real_df = pd.DataFrame({"close": [10.0]}, index=pd.DatetimeIndex(["2024-01-02"]))
    synth_fn = lambda: synthetic_ohlcv("600519", "2024-01-02", "2024-01-10")  # noqa: E731

    # 真实源成功
    res_real = fetch_with_fallback([("em", real_df.copy)], synth_fn, label="600519", offline=False)
    assert res_real.source == "em"
    assert not res_real.synthetic
    assert not is_synthetic(res_real.frame)

    # 真实源全部失败 + AUTO -> 合成
    def boom() -> pd.DataFrame:
        raise RuntimeError("timeout")

    res_auto = fetch_with_fallback([("em", boom)], synth_fn, label="600519", policy=SyntheticPolicy.AUTO, offline=False)
    assert res_auto.source == "synthetic"
    assert res_auto.synthetic
    assert is_synthetic(res_auto.frame)
    assert len(res_auto.errors) == 1

    # NEVER 拒绝合成
    with pytest.raises(SyntheticDataForbidden):
        fetch_with_fallback([("em", boom)], synth_fn, label="600519", policy=SyntheticPolicy.NEVER, offline=False)

    # FORCE 直接走合成
    res_force = fetch_with_fallback(
        [("em", real_df.copy)], synth_fn, label="600519", policy=SyntheticPolicy.FORCE, offline=False
    )
    assert res_force.synthetic
