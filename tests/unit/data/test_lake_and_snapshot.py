"""测试 CAS Parquet 数据湖（upsert、DuckDB 视图、GC）与不可变快照（幂等哈希、篡改检测）。"""

from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from alphapilot.data.lake import Lake, upsert
from alphapilot.data.snapshot import (
    FileSnapshotRepository,
    KnownBiasCode,
    create_snapshot,
    verify_snapshot,
)
from alphapilot.data.sources import synthetic_ohlcv


def test_upsert_new_overwrites_old_and_is_sorted() -> None:
    old = pd.DataFrame(
        {"symbol": ["600519", "600519"], "trade_date": [date(2024, 1, 2), date(2024, 1, 3)], "close": [10.0, 11.0]}
    )
    new = pd.DataFrame(
        {"symbol": ["600519", "600519"], "trade_date": [date(2024, 1, 3), date(2024, 1, 4)], "close": [11.5, 12.0]}
    )
    merged = upsert(old, new)
    assert len(merged) == 3
    assert merged["close"].tolist() == [10.0, 11.5, 12.0]


def test_lake_write_read_duckdb_asof_and_incremental_idempotency(tmp_path: Path) -> None:
    lake = Lake(tmp_path / "lake")
    df_h1 = synthetic_ohlcv("600519", "2024-01-01", "2024-06-30")
    df_h2 = synthetic_ohlcv("600519", "2024-06-20", "2024-09-30")

    lake.write_daily("600519", df_h1, source="synthetic")
    assert lake.last_date("600519") == pd.Timestamp("2024-06-28")

    lake.write_daily("600519", df_h2, source="synthetic")
    full = lake.read_daily(["600519"])
    expected_len = len(pd.bdate_range("2024-01-01", "2024-09-30"))
    assert len(full) == expected_len

    # 重复写入幂等，对象数不增长
    res_dup = lake.write_daily("600519", df_h2, source="synthetic")
    assert res_dup.objects_created == 0
    assert len(lake.read_daily(["600519"])) == expected_len

    # 写入复权因子并用 DuckDB daily_adj 视图验证 ASOF JOIN
    af = pd.DataFrame({"trade_date": [date(2024, 1, 2), date(2024, 7, 1)], "adj_factor": [1.0, 1.1]})
    lake.write_adj_factor("600519", af)
    conn = lake.duckdb()
    try:
        rows = conn.execute(
            "SELECT trade_date, close, adj_factor, adj_close FROM daily_adj "
            "WHERE symbol = '600519' AND trade_date IN (DATE '2024-06-28', DATE '2024-07-01') "
            "ORDER BY trade_date"
        ).fetchall()
    finally:
        conn.close()
    assert len(rows) == 2
    assert rows[0][2] == pytest.approx(1.0)
    assert rows[1][2] == pytest.approx(1.1)
    assert rows[1][3] == pytest.approx(rows[1][1] * 1.1)


def test_snapshot_idempotency_verification_and_gc(tmp_path: Path) -> None:
    lake = Lake(tmp_path / "lake")
    df = synthetic_ohlcv("600519", "2024-01-01", "2024-03-31")
    lake.write_daily("600519", df, source="eastmoney")

    snap_id_1, manifest_1 = create_snapshot(lake, universe_id="course_panel_v1", as_of=date(2024, 3, 31))
    snap_id_2, manifest_2 = create_snapshot(lake, universe_id="course_panel_v1", as_of=date(2024, 3, 31))
    assert snap_id_1 == snap_id_2
    assert manifest_1.content_hash == manifest_2.content_hash
    assert verify_snapshot(lake, manifest_1) == []
    assert any(b.code is KnownBiasCode.SURVIVORSHIP_CURRENT_CONSTITUENTS for b in manifest_1.known_biases)

    # 覆盖数据后产生新对象，旧对象受 manifest_1 保护时不被 gc 删除，不保护时可清理
    df_mod = df.copy()
    df_mod["close"] = df_mod["close"] * 1.01
    lake.write_daily("600519", df_mod, source="eastmoney")
    assert lake.gc(keep=[manifest_1], grace_seconds=0.0) == 0
    assert lake.gc(keep=[], grace_seconds=0.0) == 1

    # 快照仓储加载与篡改检测
    repo = FileSnapshotRepository(lake.snapshots_dir)
    loaded = repo.load(snap_id_1)
    assert loaded.content_hash == manifest_1.content_hash
    # 旧对象已被 GC 删除 -> verify 报告缺失
    errs = verify_snapshot(lake, loaded)
    assert len(errs) == 1
    assert "对象文件缺失" in errs[0]


def test_snapshot_synthetic_requires_synthetic_bias(tmp_path: Path) -> None:
    lake = Lake(tmp_path / "lake")
    lake.write_daily("600519", synthetic_ohlcv("600519", "2024-01-01", "2024-01-31"), source="synthetic")
    _, manifest = create_snapshot(lake, universe_id="course_panel_v1", is_synthetic=True, synthetic_symbols=("600519",))
    assert manifest.is_synthetic is True
    assert any(b.code is KnownBiasCode.SYNTHETIC_DATA for b in manifest.known_biases)
    assert np.isfinite(manifest.n_symbols)
