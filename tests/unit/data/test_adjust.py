"""测试 data.adjust：新浪复权因子挂载（R1/K2/R10）、除权参考价（R7）、ETF 事件日修正（R2）。"""

import numpy as np
import pandas as pd
import pytest

from alphapilot.data.adjust import (
    AdjFactorMissing,
    add_reference_columns,
    attach_adj_factor,
    etf_corrected_returns,
)


def test_attach_adj_factor_rejects_missing_factor_for_real_data() -> None:
    bars = pd.DataFrame(
        {"open": [10.0, 10.2], "close": [10.1, 10.3]},
        index=pd.DatetimeIndex(["2024-01-02", "2024-01-03"]),
    )
    with pytest.raises(AdjFactorMissing):
        attach_adj_factor(bars, None, synthetic=False)
    with pytest.raises(AdjFactorMissing):
        attach_adj_factor(bars, pd.DataFrame(columns=["adj_factor"]), synthetic=False)


def test_attach_adj_factor_synthetic_forces_one() -> None:
    bars = pd.DataFrame(
        {"open": [10.0, 10.5], "close": [10.2, 10.8]},
        index=pd.DatetimeIndex(["2024-01-02", "2024-01-03"]),
    )
    factor = pd.DataFrame({"adj_factor": [1.5]}, index=pd.DatetimeIndex(["2024-01-01"]))
    out = attach_adj_factor(bars, factor, synthetic=True)
    assert (out["adj_factor"] == 1.0).all()
    assert np.allclose(out["adj_close"], bars["close"])


def test_attach_adj_factor_step_and_ex_div_reference_price() -> None:
    # 2024-06-20 除息 1 元：前一日收盘 10.00，除权参考价 9.00，当日收盘 9.45 -> 等比复权收益 = +5%
    dates = pd.DatetimeIndex(["2024-06-18", "2024-06-19", "2024-06-20", "2024-06-21"])
    bars = pd.DataFrame({"open": [9.8, 10.0, 9.0, 9.5], "close": [10.0, 10.0, 9.45, 9.50]}, index=dates)
    factor = pd.DataFrame({"adj_factor": [1.0, 10.0 / 9.0]}, index=pd.DatetimeIndex(["2024-01-01", "2024-06-20"]))
    adj = attach_adj_factor(bars, factor, synthetic=False)
    ex_ret = float(adj["adj_close"].iloc[2] / adj["adj_close"].iloc[1] - 1.0)
    assert ex_ret == pytest.approx(0.05, abs=1e-12)

    ref = add_reference_columns(adj)
    assert bool(ref["is_ex_dividend"].iloc[2]) is True
    assert float(ref["pre_close"].iloc[2]) == pytest.approx(9.00)
    assert bool(ref["is_ex_dividend"].iloc[3]) is False
    assert float(ref["pre_close"].iloc[3]) == pytest.approx(9.45)


def test_etf_corrected_returns_handles_dividend_and_split() -> None:
    dates = pd.bdate_range("2024-01-02", periods=11)
    # Day 2: 现金分红 0.10（加减法复权：此后 5 天 hfq - raw 恒为 +0.10；raw 从 4.00 除息至 3.90，收盘 3.94）
    # Day 8: 1拆2（等比复权：raw 4.00 -> 2.02，hfq 4.10 -> 4.141，之后按 2x 比例波动）
    raw = pd.Series([3.95, 4.00, 3.94, 3.96, 3.98, 3.99, 4.00, 4.00, 2.02, 2.04, 2.06], index=dates)
    hfq = pd.Series([3.95, 4.00, 4.04, 4.06, 4.08, 4.09, 4.10, 4.10, 4.141, 4.182, 4.223], index=dates)
    ret, events = etf_corrected_returns(raw, hfq, tol=0.002)
    assert list(events["kind"]) == ["cash_dividend", "split"]
    # 现金分红日：r = 3.94 / (4.00 - 0.10) - 1
    assert float(ret.iloc[2]) == pytest.approx(3.94 / 3.90 - 1.0, abs=1e-9)
    # 拆分日：用 hfq 收益 4.141 / 4.10 - 1 = +1%
    assert float(ret.iloc[8]) == pytest.approx(0.01, abs=1e-9)
    # 普通交易日完全等于 raw 收益
    assert float(ret.iloc[9]) == pytest.approx(2.04 / 2.02 - 1.0, abs=1e-12)
