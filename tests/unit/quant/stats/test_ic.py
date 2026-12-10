import numpy as np
import pandas as pd
import pytest
from statsmodels.stats.multitest import multipletests

from alphapilot.quant.stats.ic import coverage, ic_stats, ic_summary, mean_cs_corr, rank_ic_series, split_half
from alphapilot.quant.stats.multiple import (
    benjamini_hochberg,
    correct,
    deflated_sharpe,
    expected_max_sr,
    expected_max_sr_from_trials,
    holm,
)


def test_rank_ic_by_date() -> None:
    """迁移自 qtc test_interview.py::test_rank_ic_by_date（输入转为宽表 date × symbol）。"""
    factor = pd.DataFrame(
        [[1.0, 2.0, 3.0, 4.0], [1.0, 2.0, 3.0, 4.0]],
        index=["d1", "d2"],
        columns=["s1", "s2", "s3", "s4"],
    )
    fwd = pd.DataFrame(
        [[0.1, 0.2, 0.3, 0.4], [0.4, 0.3, 0.2, 0.1]],
        index=["d1", "d2"],
        columns=["s1", "s2", "s3", "s4"],
    )
    ic = rank_ic_series(factor, fwd, min_obs=3)
    assert ic["d1"] == pytest.approx(1.0)
    assert ic["d2"] == pytest.approx(-1.0)


def test_holm_and_bh_match_statsmodels(rng: np.random.Generator) -> None:
    pvals = rng.uniform(0.0, 1.0, size=25)
    _, sm_holm, _, _ = multipletests(pvals, method="holm")
    _, sm_bh, _, _ = multipletests(pvals, method="fdr_bh")
    np.testing.assert_allclose(holm(pvals), sm_holm, atol=1e-12)
    np.testing.assert_allclose(benjamini_hochberg(pvals), sm_bh, atol=1e-12)


def test_expected_max_sr_and_correct_edge_cases() -> None:
    assert expected_max_sr(1, 0.5) == 0.0
    assert expected_max_sr(10, float("nan")) == 0.0
    assert expected_max_sr_from_trials([0.3]) == 0.0  # K5 修复：n=1 不返回 -inf

    # 仅有 1 个有效 factor.evaluate trial + 1 个失败 trial：sr_std 退化为 0.0，DSR 不得为 NaN
    corr = correct(
        targets=[1],
        ledger_p={1: 0.01, 2: 1.0},
        ledger_sr={1: 0.4},
        n_obs={1: 50},
        watermark=2,
        skew={1: -0.2},
        kurt={1: 3.5},
    )
    assert corr.n == 2
    assert corr.sr_std == 0.0
    assert np.isfinite(corr.dsr[1])
    assert corr.p_holm[1] == pytest.approx(0.02)
    assert deflated_sharpe(0.5, 60, 10, 0.2) > 0.5


def test_ic_stats_split_half_coverage_and_corr(rng: np.random.Generator) -> None:
    idx = pd.bdate_range("2024-01-02", periods=20)
    cols = [f"s{i}" for i in range(30)]
    f1 = pd.DataFrame(rng.normal(size=(20, 30)), index=idx, columns=cols)
    f2 = f1 + 0.1 * rng.normal(size=(20, 30))
    mask = pd.DataFrame(True, index=idx, columns=cols)
    assert coverage(f1, mask) == pytest.approx(1.0)
    assert mean_cs_corr(f1, f2) > 0.9
    ic = rank_ic_series(f1, f2, min_obs=10)
    st = ic_stats(ic)
    assert st.n == 20
    assert st.ic > 0.9
    h1, h2 = split_half(ic)
    assert h1.n == 10
    assert h2.n == 10
    assert set(ic_summary(ic).index) == {"ic_mean", "ic_std", "icir", "t", "pos_ratio", "n"}
