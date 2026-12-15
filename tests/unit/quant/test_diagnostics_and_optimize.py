"""量化内核 diagnostics 与 portfolio.optimize 单元测试（补齐分包覆盖率 ≥ 85% 门槛）。"""

from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from alphapilot.quant.factors.diagnostics import diagnose, ic_series, ic_table
from alphapilot.quant.portfolio.optimize import (
    annualize,
    gmv_weights,
    inverse_vol_weights,
    risk_contribution,
    tangency_weights,
    walk_forward,
)


@pytest.mark.unit
def test_factor_diagnostics_effective_reversed_and_insignificant() -> None:
    rng = np.random.default_rng(42)
    dates = pd.bdate_range("2022-01-03", periods=80)
    codes = [f"6000{i:02d}" for i in range(30)]
    fwd = pd.DataFrame(rng.normal(0.0, 0.02, size=(len(dates), len(codes))), index=dates, columns=codes)

    # 构造严格正负抵消的零均值 IC 噪声因子，避免随机种子 5% 偶然显著
    half = len(dates) // 2
    sym_noise = np.vstack([fwd.to_numpy()[:half], -fwd.to_numpy()[half:]])
    clean = {
        "strong_pos": fwd + rng.normal(0.0, 0.005, size=fwd.shape),
        "strong_neg": -fwd + rng.normal(0.0, 0.005, size=fwd.shape),
        "pure_noise": pd.DataFrame(sym_noise, index=dates, columns=codes),
    }

    series = ic_series(clean, fwd)
    assert list(series.columns) == ["strong_pos", "strong_neg", "pure_noise"]
    assert series["strong_pos"].mean() > 0.5
    assert series["strong_neg"].mean() < -0.5

    tbl = ic_table(clean, fwd, n_groups=5)
    assert {"ic_mean", "ic_std", "icir", "t", "long_short_mean", "monotonicity"} <= set(tbl.columns)
    assert float(tbl["monotonicity"].loc["strong_pos"]) > 0.9
    assert float(tbl["monotonicity"].loc["strong_neg"]) < -0.9

    verdicts = diagnose(tbl, min_abs_t=2.0)
    assert verdicts["strong_pos"] == "effective"
    assert verdicts["strong_neg"] == "reversed"
    assert verdicts["pure_noise"] == "insignificant"


@pytest.mark.unit
def test_portfolio_optimize_weights_risk_and_walk_forward() -> None:
    rng = np.random.default_rng(7)
    dates = pd.bdate_range("2021-01-04", periods=320)
    assets = ["A", "B", "C", "D"]
    rets = pd.DataFrame(
        rng.normal([0.0005, 0.0003, 0.0002, 0.0001], [0.01, 0.015, 0.02, 0.025], size=(len(dates), len(assets))),
        index=dates,
        columns=assets,
    )

    mu, sigma_df = annualize(rets)
    sigma = sigma_df.to_numpy(dtype=float)

    w_gmv = gmv_weights(sigma)
    assert np.isclose(w_gmv.sum(), 1.0)

    w_tan = tangency_weights(mu.to_numpy(dtype=float), sigma, rf=0.0)
    assert np.isclose(w_tan.sum(), 1.0)

    w_iv = inverse_vol_weights(sigma)
    assert np.isclose(w_iv.sum(), 1.0)
    assert (w_iv > 0).all()
    assert w_iv[0] > w_iv[-1]

    rc = risk_contribution(w_iv, sigma)
    sigma_p = float(np.sqrt(w_iv @ sigma @ w_iv))
    assert np.isclose(rc.sum(), sigma_p, rtol=1e-10)

    port_ret, weights_df, ann_turnover = walk_forward(
        rets,
        lambda win: inverse_vol_weights(win.cov().to_numpy(dtype=float)),
        lookback=60,
        freq="ME",
    )
    assert len(port_ret) > 100
    assert list(weights_df.columns) == assets
    assert np.allclose(weights_df.sum(axis=1).to_numpy(dtype=float), 1.0)
    assert ann_turnover >= 0.0
