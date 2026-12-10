"""Layer-2 Golden 测试（golden-qtc）：对拍 ../qtc/data/cache 与 ../qtc/outputs 冻结基准（atol=1e-8）。

当 AP_REQUIRE_GOLDEN=1 且 ../qtc 缓存缺失时直接失败；否则优雅跳过。
"""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pytest
import yaml

from alphapilot.core.errors import PipelineError
from alphapilot.core.runtime import configure_threads
from alphapilot.data.importers import import_qtc
from alphapilot.data.lake import Lake
from alphapilot.data.panel import DAILY_FIELDS, FactorPanel, PanelDataSource, load_course_panel
from alphapilot.pipeline import build_daily_pipeline
from alphapilot.quant.config import load_config
from alphapilot.quant.dsl import DSLError, daily_fields, factor_ic, lookahead_test, validate
from alphapilot.quant.factors import build_factors, preprocess_all
from alphapilot.quant.research import (
    ResearchContext,
    default_grid,
    forward_returns,
    period_returns,
    qtc09_split,
    rebalance_dates,
    run_grid,
)
from alphapilot.quant.rules.tradability import tradable_status
from alphapilot.quant.stats.ic import ic_stats, split_half

QTC_ROOT = Path(__file__).resolve().parents[3] / "qtc"
QTC_CACHE = QTC_ROOT / "data" / "cache"
QTC_P10_TRIALS = QTC_ROOT / "outputs" / "phase-10" / "09_agent_trial_log.jsonl"
QTC_P14_TRIALS = QTC_ROOT / "outputs" / "phase-14" / "trials.jsonl"
KEYMAP_PATH = Path(__file__).resolve().parent / "keymap.yaml"


def _path_accessible(path: Path) -> bool:
    try:
        return path.exists()
    except OSError:
        return False


def _require_qtc_cache() -> None:
    required = [
        QTC_CACHE / "factor_panel_daily.parquet",
        QTC_CACHE / "factor_panel_info.parquet",
        QTC_CACHE / "factor_panel_fin.parquet",
        QTC_CACHE / "factor_panel_bench.parquet",
    ]
    missing = [str(p) for p in required if not _path_accessible(p)]
    if missing:
        msg = f"缺少或无法访问 qtc 缓存文件：{missing}"
        if os.getenv("AP_REQUIRE_GOLDEN") == "1":
            pytest.fail(msg)
        pytest.skip(msg)


@pytest.fixture(scope="module")
def imported_qtc_panel(tmp_path_factory: pytest.TempPathFactory) -> FactorPanel:
    _require_qtc_cache()
    configure_threads(4)
    lake_dir = tmp_path_factory.mktemp("golden_qtc_lake")
    lake = Lake(lake_dir)
    rep = import_qtc(QTC_CACHE, lake, include=("panel",))
    assert rep.symbols == 132
    return load_course_panel(lake)


def test_golden_g_d1_panel_parity_with_qtc_cache(imported_qtc_panel: FactorPanel) -> None:
    """G-D1：经 import_qtc → CAS Lake → build_panel 重建的面板与 qtc 原始缓存完全一致（132 × 1735）。"""
    daily_raw = pd.read_parquet(QTC_CACHE / "factor_panel_daily.parquet")
    info_raw = pd.read_parquet(QTC_CACHE / "factor_panel_info.parquet")
    bench_raw = pd.read_parquet(QTC_CACHE / "factor_panel_bench.parquet")

    panel = imported_qtc_panel
    assert len(panel.codes) == 132
    assert len(panel.dates) == 1735
    assert list(panel.codes) == sorted(info_raw.index.astype(str).tolist())
    assert panel.dates.equals(bench_raw.index)

    for fld in DAILY_FIELDS:
        expected = daily_raw[fld].unstack("code").reindex(index=bench_raw.index, columns=panel.codes)
        if fld in ("float_shares", "total_shares", "adj_factor"):
            expected = expected.ffill()
        actual = getattr(panel, fld)
        assert np.allclose(actual.to_numpy(dtype=float), expected.to_numpy(dtype=float), atol=1e-8, equal_nan=True), fld


def test_golden_g_l2_lesson09_agent_trials_exact_parity(imported_qtc_panel: FactorPanel) -> None:
    """G-L2：复现 qtc Phase 10 09 课全部 8 条试验（含 1 条拒绝、6 条 IS、1 条 holdout），atol=1e-8。"""
    if not QTC_P10_TRIALS.exists():
        if os.getenv("AP_REQUIRE_GOLDEN") == "1":
            pytest.fail(f"缺少 qtc 基准日志：{QTC_P10_TRIALS}")
        pytest.skip("缺少 09_agent_trial_log.jsonl")

    panel = imported_qtc_panel
    split = qtc09_split(data_end=panel.dates[-1].date())
    is_dates = split.is_signal_dates(panel.dates, horizon=5, sample_every=5)
    ho_dates = split.holdout_signal_dates(panel.dates, horizon=5, sample_every=5)
    assert len(is_dates) == 170
    assert len(ho_dates) == 102

    fields = daily_fields(panel)
    all_dates = is_dates.union(ho_dates)
    fwd = forward_returns(panel, all_dates, 5)
    mask = tradable_status(panel, all_dates)["all"]

    records = [json.loads(line) for line in QTC_P10_TRIALS.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(records) == 8

    for rec in records:
        expr = str(rec["expr"])
        if rec["status"] == "rejected":
            with pytest.raises(DSLError):
                validate(expr)
            continue

        target_dates = ho_dates if rec["status"] == "holdout" else is_dates
        # G-L1/L2 使用 strict_inf=False 复现 qtc 行为（见 divergences.yaml: dsl.inner_inf）
        ic_s = factor_ic(expr, fields, target_dates, fwd.loc[target_dates], mask.loc[target_dates], strict_inf=False)
        st = ic_stats(ic_s)
        assert st.n == int(rec["n"]), expr
        assert st.ic == pytest.approx(float(rec["ic"]), abs=1e-8), expr
        assert st.icir == pytest.approx(float(rec["icir"]), abs=1e-8), expr
        assert st.t == pytest.approx(float(rec["t"]), abs=1e-8), expr
        assert st.p == pytest.approx(float(rec["p"]), abs=1e-8), expr
        if "ic_h1" in rec:
            h1, h2 = split_half(ic_s)
            assert h1.ic == pytest.approx(float(rec["ic_h1"]), abs=1e-8), expr
            assert h2.ic == pytest.approx(float(rec["ic_h2"]), abs=1e-8), expr
        assert lookahead_test(expr, fields, pd.Timestamp("2022-12-20"), n_check=20, strict_inf=False) is True


def test_golden_g_b1_phase14_grid_and_pipeline_parity(imported_qtc_panel: FactorPanel) -> None:
    """G-B1 / G-P1：对拍 qtc Phase 14 全部 24 次网格试验（equal/icw/ridge 严格 1e-8，hgb 容忍 sklearn 次版本差异）。"""
    if not QTC_P14_TRIALS.exists():
        if os.getenv("AP_REQUIRE_GOLDEN") == "1":
            pytest.fail(f"缺少 qtc Phase 14 基准日志：{QTC_P14_TRIALS}")
        pytest.skip("缺少 phase-14/trials.jsonl")

    panel = imported_qtc_panel
    dates = rebalance_dates(panel.dates, "2019-01-01", "2024-12-31")
    assert len(dates) == 72

    # G-F1 / G-F2 smoke
    raw = build_factors(panel, dates)
    clean = preprocess_all(raw, panel, tradable_status(panel, dates)["all"], neutral=True)
    assert len(clean) == 8
    assert period_returns(panel, dates).shape == (72, 132)

    cfg = load_config("configs/strategy.yaml")
    ds = PanelDataSource(panel)
    ctx = ResearchContext(ds)
    split = qtc09_split(data_end=panel.dates[-1].date())
    grid = default_grid(cfg)
    table, _, _ = run_grid(ctx, grid, split=split)

    keymap: dict[str, dict[str, str]] = yaml.safe_load(KEYMAP_PATH.read_text(encoding="utf-8"))
    grid_map = keymap["grid_metrics"]
    ref_records: list[dict[str, Any]] = [
        json.loads(line) for line in QTC_P14_TRIALS.read_text(encoding="utf-8").splitlines() if line.strip()
    ]
    assert len(ref_records) == 24

    rows = table.to_dict(orient="index")
    for rec in ref_records:
        label = str(rec["label"])
        model = str(rec["config"]["model"])
        assert label in rows
        row = rows[label]
        # equal / icw / ridge 要求 1e-8 严格对齐；hgb 见 divergences.yaml (sklearn 1.9 vs 1.10)
        tol = 1e-8 if model != "hgb" else 1e-4
        for cn_k, en_k in grid_map.items():
            assert float(row[en_k]) == pytest.approx(float(rec["metrics"][cn_k]), abs=tol), f"{label}.{en_k}"

    # G-P1：3 个常规调仓日每日流水线正常产出合规调仓指令；930 极端涨停日触发覆盖率护栏
    for dt in (date(2024, 6, 28), date(2024, 8, 30), date(2024, 12, 31)):
        pipe = build_daily_pipeline(cfg, ds)
        res = pipe.run(dt, cash=1_000_000.0)
        assert [s.status for s in res.steps] == ["OK"] * 5
        assert len(res.orders) > 0
        assert sum(o.est_value + o.est_fee for o in res.orders) <= 1_000_000.0

    # 2024-09-30 涨停潮（仅 53/132 只可交易，覆盖率 40.2% < 80%），默认护栏应拒单
    with pytest.raises(PipelineError, match="可打分股票占比过低"):
        build_daily_pipeline(cfg, ds).run(date(2024, 9, 30), cash=1_000_000.0)
