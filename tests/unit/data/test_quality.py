"""测试 data.quality（迁移自 phase-01 test_quality.py + 面板质量报告）。"""

from pathlib import Path

import pandas as pd

from alphapilot.data.quality import QualityReport, check_quality, panel_quality_report, summarize, write_report
from alphapilot.data.sources import synthetic_ohlcv, synthetic_panel


def _clean_bars() -> pd.DataFrame:
    dates = pd.bdate_range("2024-01-02", periods=5)
    return pd.DataFrame(
        {
            "symbol": "600519",
            "trade_date": dates,
            "open": [10.0, 10.2, 10.4, 10.6, 10.8],
            "high": [10.3, 10.5, 10.7, 10.9, 11.1],
            "low": [9.9, 10.1, 10.3, 10.5, 10.7],
            "close": [10.2, 10.4, 10.6, 10.8, 11.0],
            "volume": [1000.0] * 5,
            "amount": [10000.0] * 5,
        }
    )


def test_check_quality_passes_clean_data() -> None:
    df = synthetic_ohlcv("600519", "2024-01-01", "2024-03-31").reset_index().rename(columns={"date": "trade_date"})
    issues = check_quality(df)
    assert issues.empty


def test_check_quality_detects_all_anomaly_types() -> None:
    df = _clean_bars()
    # 注入各种异常
    dup_row = df.iloc[[0]].copy()
    df.loc[1, "close"] = float("nan")  # missing_price
    df.loc[2, "low"] = -1.0  # non_positive_price
    df.loc[3, "volume"] = -100.0  # negative_volume
    df.loc[4, "high"] = 9.0  # ohlc_invalid (high < low/close)
    bad = pd.concat([df, dup_row], ignore_index=True)

    issues = check_quality(bad)
    checks = set(issues["check"])
    assert {"duplicate_key", "missing_price", "non_positive_price", "negative_volume", "ohlc_invalid"}.issubset(checks)
    summary = summarize(issues)
    assert int(summary["duplicate_key"]) >= 1


def test_check_quality_limit_breach_respects_board_and_date() -> None:
    # 创业板 2020-08-24 前涨跌幅 10%，+15% 应报警；2020-08-24 后涨跌幅 20%，+15% 合法
    before = pd.DataFrame(
        {
            "symbol": ["300750", "300750"],
            "trade_date": [pd.Timestamp("2020-08-10"), pd.Timestamp("2020-08-11")],
            "open": [10.0, 11.5],
            "high": [10.0, 11.5],
            "low": [10.0, 11.5],
            "close": [10.0, 11.5],
            "volume": [1000.0, 1000.0],
        }
    )
    after = pd.DataFrame(
        {
            "symbol": ["300750", "300750"],
            "trade_date": [pd.Timestamp("2020-09-01"), pd.Timestamp("2020-09-02")],
            "open": [10.0, 11.5],
            "high": [10.0, 11.5],
            "low": [10.0, 11.5],
            "close": [10.0, 11.5],
            "volume": [1000.0, 1000.0],
        }
    )
    assert "limit_breach" in set(check_quality(before)["check"])
    assert "limit_breach" not in set(check_quality(after)["check"])


def test_check_quality_adj_jump_and_gap_and_write_report(tmp_path: Path) -> None:
    df = _clean_bars()
    df.loc[4, "trade_date"] = pd.Timestamp("2024-02-05")  # 间隔超过 10 天
    af = pd.DataFrame(
        {
            "symbol": ["600519", "600519"],
            "trade_date": [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")],
            "adj_factor": [1.0, 2.5],  # > 1.5 跳变
        }
    )
    issues = check_quality(df, adj_factor=af)
    assert {"gap", "adj_jump"}.issubset(set(issues["check"]))

    report = QualityReport(items=[], issues=issues)
    md_path, json_path = write_report(report, tmp_path)
    assert md_path.exists()
    assert json_path.exists()
    assert "adj_jump" in md_path.read_text(encoding="utf-8")


def test_panel_quality_report_runs_on_synthetic_panel() -> None:
    panel = synthetic_panel(n=30, seed=7)
    rep = panel_quality_report(panel)
    assert len(rep.items) == 5
    assert "post_listing_missing_rate" in {i.check for i in rep.items}
    assert "数据质量报告" in rep.to_markdown()
