"""测试 M1 CLI：`ap data import-qtc/status/snapshot` 与 `ap backtest run`（含 SealedWindowError 退出码 5）。"""

import json
from pathlib import Path

import pandas as pd
import pytest
from typer.testing import CliRunner

from alphapilot.cli.main import EXIT_GUARDRAIL, app, exit_code_for
from alphapilot.core.errors import SealedWindowError
from alphapilot.data.panel import DAILY_FIELDS
from alphapilot.data.sources import synthetic_panel

runner = CliRunner()


def _make_mock_qtc_cache(tmp_path: Path) -> Path:
    src = tmp_path / "qtc_cache"
    src.mkdir()
    panel = synthetic_panel(n=20, seed=7)
    frames = {f: getattr(panel, f).stack() for f in DAILY_FIELDS}
    daily = pd.DataFrame(frames)
    daily.index.names = ["date", "code"]
    daily.to_parquet(src / "factor_panel_daily.parquet")
    panel.info.to_parquet(src / "factor_panel_info.parquet")
    panel.fin.to_parquet(src / "factor_panel_fin.parquet")
    panel.bench.to_parquet(src / "factor_panel_bench.parquet")
    return src


def test_cli_data_import_status_and_snapshot(tmp_path: Path) -> None:
    src = _make_mock_qtc_cache(tmp_path)
    lake_dir = tmp_path / "lake"

    r_imp = runner.invoke(app, ["data", "import-qtc", "--src", str(src), "--lake", str(lake_dir), "--json"])
    assert r_imp.exit_code == 0, r_imp.output
    imp_data = json.loads(r_imp.stdout)
    assert imp_data["import"]["symbols"] == 20
    assert imp_data["snapshot"]["snapshot_id"].startswith("snap_")

    r_stat = runner.invoke(app, ["data", "status", "--lake", str(lake_dir), "--json"])
    assert r_stat.exit_code == 0, r_stat.output
    stat_data = json.loads(r_stat.stdout)
    assert stat_data["daily_symbols"] == 20
    assert stat_data["latest_snapshot"]["snapshot_id"] == imp_data["snapshot"]["snapshot_id"]

    # 幂等快照创建与校验
    r_snap = runner.invoke(app, ["data", "snapshot", "--lake", str(lake_dir), "--json"])
    assert r_snap.exit_code == 0, r_snap.output
    snap_data = json.loads(r_snap.stdout)
    assert snap_data["snapshot_id"] == imp_data["snapshot"]["snapshot_id"]
    assert snap_data["verified"] is True


def test_cli_backtest_is_succeeds_and_sealed_window_rejected(tmp_path: Path) -> None:
    out_dir = tmp_path / "bt_out"
    # 默认区间（IS: 2020-01-01..2022-12-31）应通过
    r_ok = runner.invoke(
        app,
        [
            "backtest",
            "run",
            "-c",
            "configs/strategy.yaml",
            "--synthetic",
            "--out",
            str(out_dir),
            "--json",
        ],
    )
    assert r_ok.exit_code == 0, r_ok.output
    data = json.loads(r_ok.stdout)
    assert data["window"] == "IS"
    assert data["is_synthetic"] is True
    assert data["holdout_window_id"] is None
    assert (out_dir / "summary.json").exists()
    assert (out_dir / "trials.jsonl").exists()

    # 请求覆盖 HOLDOUT（2020-01-01..2024-12-31）且未加 --allow-sealed-window → 抛 SealedWindowError（退出码 5）
    r_blocked = runner.invoke(
        app,
        [
            "backtest",
            "run",
            "-c",
            "configs/strategy.yaml",
            "--from",
            "2020-01-01",
            "--to",
            "2024-12-31",
            "--synthetic",
        ],
    )
    assert r_blocked.exit_code != 0
    assert isinstance(r_blocked.exception, SealedWindowError)
    assert exit_code_for(r_blocked.exception) == EXIT_GUARDRAIL

    # 显式加 --allow-sealed-window → 放行并记录 window=HOLDOUT 与 holdout_window_id
    r_allowed = runner.invoke(
        app,
        [
            "backtest",
            "run",
            "-c",
            "configs/strategy.yaml",
            "--from",
            "2020-01-01",
            "--to",
            "2024-12-31",
            "--allow-sealed-window",
            "--synthetic",
            "--json",
        ],
    )
    assert r_allowed.exit_code == 0, r_allowed.output
    allowed_data = json.loads(r_allowed.stdout)
    assert allowed_data["window"] == "HOLDOUT"
    assert allowed_data["holdout_window_id"] == "ho:2023-01-01:2025-02-14"


def test_cli_backtest_rejects_invalid_factors_flag() -> None:
    res = runner.invoke(app, ["backtest", "run", "--factors", "invalid", "--synthetic"])
    assert res.exit_code != 0
    assert res.exception is not None
    with pytest.raises(Exception, match="builtin"):
        raise res.exception
