"""测试 FactorPanel、PanelDataSource 协议兼容与 qtc 缓存导入器。"""

from pathlib import Path

import numpy as np
import pandas as pd

from alphapilot.data.importers import import_qtc
from alphapilot.data.lake import Lake
from alphapilot.data.panel import DAILY_FIELDS, PanelDataSource, load_course_panel
from alphapilot.data.sources import synthetic_panel
from alphapilot.data.universe import load_universe_specs
from alphapilot.quant.contracts import DataSource, FactorPanelLike


def test_synthetic_panel_satisfies_protocols() -> None:
    panel = synthetic_panel(n=30, seed=7)
    assert isinstance(panel, FactorPanelLike)
    assert panel.is_synthetic is True
    assert len(panel.codes) == 30

    ds = PanelDataSource(panel)
    assert isinstance(ds, DataSource)
    as_of = ds.update("2024-12-31")
    assert as_of <= pd.Timestamp("2024-12-31")
    rebal = ds.rebalance_dates("2020-01-01", "2020-12-31")
    assert len(rebal) == 12
    pret = ds.period_returns(rebal)
    assert pret.shape == (12, 30)
    bret = ds.bench_returns(rebal, "hs300")
    assert len(bret) == 12


def test_import_qtc_roundtrip_and_skips_em_qfq(tmp_path: Path) -> None:
    # 用小型合成面板构造一个模拟 qtc/data/cache 目录
    src = tmp_path / "qtc_cache"
    src.mkdir()
    panel = synthetic_panel(n=20, seed=11)

    frames = {f: getattr(panel, f).stack() for f in DAILY_FIELDS}
    daily = pd.DataFrame(frames)
    daily.index.names = ["date", "code"]
    daily.to_parquet(src / "factor_panel_daily.parquet")
    panel.info.to_parquet(src / "factor_panel_info.parquet")
    panel.fin.to_parquet(src / "factor_panel_fin.parquet")
    panel.bench.to_parquet(src / "factor_panel_bench.parquet")

    # 放入一个必须被 R1 跳过的东财 qfq 文件
    pd.DataFrame({"close": [1.0]}).to_parquet(src / "stock_600519_qfq_20200101_20241231.parquet")

    lake = Lake(tmp_path / "lake")
    rep = import_qtc(src, lake)
    assert rep.symbols == 20
    assert rep.files_read == 4
    assert any(name == "stock_600519_qfq_20200101_20241231.parquet" for name, _ in rep.skipped)

    # 从数据湖重建面板并验证数值一致
    rebuilt = load_course_panel(lake)
    assert list(rebuilt.codes) == list(panel.codes)
    assert len(rebuilt.dates) == len(panel.dates)
    assert np.allclose(
        rebuilt.adj_close.fillna(0.0).to_numpy(),
        panel.adj_close.fillna(0.0).to_numpy(),
        atol=1e-10,
    )
    assert np.allclose(
        rebuilt.bench["hs300_close"].to_numpy(),
        panel.bench["hs300_close"].to_numpy(),
        atol=1e-10,
    )


def test_load_universe_specs_from_repo_config() -> None:
    default_id, specs = load_universe_specs(Path("configs/universe.yaml"))
    assert default_id == "course_panel_v1"
    assert "course_panel_v1" in specs
    assert "hs300_current" in specs
