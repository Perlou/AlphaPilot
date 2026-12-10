from collections.abc import Sequence

import numpy as np
import pandas as pd
import pytest

from alphapilot.quant.stats.performance import max_drawdown, max_drawdown_nav, performance_report


def _max_drawdown_bruteforce(nav: Sequence[float]) -> float:
    best = 0.0
    for i in range(len(nav)):
        for j in range(i, len(nav)):
            best = max(best, 1.0 - nav[j] / nav[i])
    return best


def test_max_drawdown_example() -> None:
    """迁移自 qtc test_interview.py::test_max_drawdown_example。"""
    assert max_drawdown_nav([1.0, 1.2, 0.9, 1.1, 0.8, 1.3]) == pytest.approx(1.0 / 3.0)
    assert max_drawdown_nav([1.0, 1.1, 1.2]) == 0.0
    with pytest.raises(ValueError, match="不能为空"):
        max_drawdown_nav([])


@pytest.mark.parametrize("seed", range(5))
def test_max_drawdown_matches_bruteforce(seed: int) -> None:
    """迁移自 qtc test_interview.py::test_max_drawdown_matches_bruteforce[0-4]。"""
    rng = np.random.default_rng(seed)
    nav = list(np.cumprod(1.0 + rng.normal(0.0, 0.05, 60)))
    assert max_drawdown_nav(nav) == pytest.approx(_max_drawdown_bruteforce(nav))


def test_performance_report_english_keys(rng: np.random.Generator) -> None:
    idx = pd.bdate_range("2024-01-02", periods=60)
    ret = pd.Series(rng.normal(0.001, 0.01, len(idx)), index=idx)
    rep = performance_report(ret)
    assert {"ann_ret", "ann_vol", "sharpe", "sortino", "max_dd", "calmar"} <= set(rep.index)
    assert max_drawdown(ret) <= 0.0
