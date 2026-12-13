"""agents/common 单元测试：占位符、render、faithfulness 问题码、evidence_level 全分支与防泄漏扫描。"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import pytest

from alphapilot.agents.common import (
    NEGATIVE_SENTENCE,
    ContextBuilder,
    ContextLeakError,
    FactStore,
    assert_no_leak,
    check_faithfulness,
    compute_max_cutoff,
    evidence_level,
    holdout_verdict,
    holm_adjust,
    render_fallback_report,
    render_report,
    sanitize_goal,
)
from alphapilot.llm import load_llm_config


def _sample_facts(*, outcome: str = "registered") -> FactStore:
    return FactStore(
        run={
            "run_id": "run_demo_1",
            "goal": "低波动与短期反转",
            "n_trials": 3,
            "max_trials": 14,
            "n_hypotheses": 2,
            "n_candidates": 1,
            "n_eligible": 1,
            "llm_cost_usd": 0.0425,
            "outcome": outcome,
        },
        ledger={"n_trials": 15, "sr_std": 0.1234},
        cfg={
            "horizon": 5,
            "sample_every": 5,
            "split": {
                "is_start": "2019-01-02",
                "is_end": "2022-12-30",
                "holdout_start": "2023-01-03",
                "holdout_end": "2025-02-14",
            },
        },
        snapshot={"id": "snap_1", "n_symbols": 60, "is_synthetic": True},
        trials={
            "42": {
                "expr": "-ts_std(ret, 20)",
                "status": "ok",
                "ic": 0.0312,
                "icir": 0.521,
                "t": 4.21,
                "p": 0.001,
                "coverage": 0.94,
                "lookahead_ok": True,
            }
        },
        candidates={
            "a1b2c3d4e5f6": {
                "expr": "-ts_std(ret, 20)",
                "p_holm": 0.004,
                "q_bh": 0.004,
                "dsr": 0.991,
                "max_corr": 0.21,
                "hard_fail": [],
            }
        },
        holdouts={
            "a1b2c3d4e5f6": {
                "ic": 0.025,
                "icir": 0.41,
                "t": 2.95,
                "p": 0.004,
                "verdict": "consistent",
                "evidence_level": "PSEUDO_OOS",
                "contamination": "full",
            }
        },
        hypotheses=[
            {"hid": 1, "statement": "低波动溢价", "family": "volatility", "status": "candidate", "fail_reasons": []},
            {
                "hid": 2,
                "statement": "短期反转",
                "family": "reversal",
                "status": "failed",
                "fail_reasons": ["not_significant"],
            },
        ],
    )


def test_placeholder_render_provenance_links_and_plain_mode() -> None:
    facts = _sample_facts()
    tpl = "试验 ICIR={{trial:42.icir|f2}}，收益={{run:self.n_trials}}，未知={{trial:999.ic}}"

    res_rich = render_report(tpl, facts, plain=False)
    assert "[0.52](ap://trial/42?field=icir)" in res_rich.md
    assert "收益=3" in res_rich.md
    assert res_rich.unresolved == ["trial:999.ic"]

    res_plain = render_report(tpl, facts, plain=True)
    assert "ICIR=0.52" in res_plain.md
    assert "ap://" not in res_plain.md


def test_faithfulness_all_issue_codes_and_fallback_always_passes() -> None:
    facts = _sample_facts(outcome="negative_budget")

    # 1. 兜底报告天然 0 block 问题
    fb = render_fallback_report(facts)
    fb_issues = check_faithfulness(fb, facts)
    block_issues = [i for i in fb_issues if i.severity == "block"]
    assert block_issues == []
    assert NEGATIVE_SENTENCE in render_report(fb, facts, plain=True).md

    # 2. 编造数字、未解析占位符、缺失章节、删掉阴性声明句、反引号内藏编造数字、中文数字警告
    bad_tpl = (
        "<!-- section:summary -->\n"
        "## 摘要\n"
        "候选 `-ts_std(ret, 20)` 表现极佳，年化收益 23.5%，反引号藏数 `收益 99.9%`，"
        "引用 {{trial:999.icir}}，共测试 3 次，进行了十四次评估。"
    )
    issues = check_faithfulness(bad_tpl, facts)
    codes = {i.code for i in issues}
    assert "F_UNRESOLVED" in codes
    assert "F_MISSING_SECTION" in codes
    assert "F_NEGATIVE_REMOVED" in codes
    assert "F_UNSOURCED_NUMBER" in codes
    assert "W_LITERAL_NUMBER" in codes
    assert "W_CHINESE_NUMERAL" in codes
    # 确认 `-ts_std(ret, 20)` 中的 20 被豁免，而 `收益 99.9%` 中的 99.9% 没有被豁免
    unsourced_tokens = {i.detail for i in issues if i.code == "F_UNSOURCED_NUMBER"}
    assert "23.5%" in unsourced_tokens
    assert "99.9%" in unsourced_tokens
    assert "20" not in unsourced_tokens


def test_evidence_level_all_branches_and_holdout_verdict() -> None:
    cfg = load_llm_config(Path("configs/llm.yaml"), filter_missing_keys=False, offline=False)

    # max_cutoff：deepseek-v4-pro(2026-08-13) & deepseek-flash(2026-10-17) -> 2026-10-17
    mc = compute_max_cutoff(["deepseek-v4-pro", "deepseek-flash"], cfg)
    assert mc == date(2026, 10, 17)
    # 含未知 cutoff（qwen3.5）或 interactive -> None
    assert compute_max_cutoff(["deepseek-v4-pro", "qwen3.5"], cfg) is None
    assert compute_max_cutoff(["deepseek-v4-pro"], cfg, run_kind="interactive") is None

    # IS
    assert evidence_level(
        "IS",
        date(2019, 1, 2),
        date(2022, 12, 30),
        max_cutoff=date(2026, 8, 13),
        approved_at=None,
        split_data_end=date(2025, 2, 28),
    ) == ("IS", "n/a")

    # HOLDOUT 4 种污染分支
    assert evidence_level(
        "HOLDOUT",
        date(2023, 1, 1),
        date(2025, 2, 14),
        max_cutoff=None,
        approved_at=None,
        split_data_end=date(2025, 2, 28),
    ) == ("PSEUDO_OOS", "unknown")
    assert evidence_level(
        "HOLDOUT",
        date(2023, 1, 1),
        date(2025, 2, 14),
        max_cutoff=date(2026, 8, 13),
        approved_at=None,
        split_data_end=date(2025, 2, 28),
    ) == ("PSEUDO_OOS", "full")
    assert evidence_level(
        "HOLDOUT",
        date(2023, 1, 1),
        date(2025, 2, 14),
        max_cutoff=date(2024, 6, 1),
        approved_at=None,
        split_data_end=date(2025, 2, 28),
    ) == ("PSEUDO_OOS", "partial")
    assert evidence_level(
        "HOLDOUT",
        date(2023, 1, 1),
        date(2025, 2, 14),
        max_cutoff=date(2022, 12, 31),
        approved_at=None,
        split_data_end=date(2025, 2, 28),
    ) == ("PSEUDO_OOS", "none")

    # FORWARD：晚于 approved_at、split_data_end 且晚于 cutoff -> TRUE_OOS
    assert evidence_level(
        "FORWARD",
        date(2026, 11, 10),
        date(2026, 12, 1),
        max_cutoff=date(2026, 10, 17),
        approved_at=datetime(2026, 11, 1, 10, 0, tzinfo=UTC),
        split_data_end=date(2025, 2, 28),
    ) == ("TRUE_OOS", "none")
    # FORWARD 但早于 cutoff -> PSEUDO_OOS/partial
    assert evidence_level(
        "FORWARD",
        date(2026, 9, 1),
        date(2026, 10, 1),
        max_cutoff=date(2026, 10, 17),
        approved_at=datetime(2026, 8, 1, 10, 0, tzinfo=UTC),
        split_data_end=date(2025, 2, 28),
    ) == ("PSEUDO_OOS", "partial")

    # Holm & verdict
    adj = holm_adjust([0.01, 0.04])
    assert adj == pytest.approx([0.02, 0.04])
    assert holdout_verdict(0.03, 0.02, 0.01) == "consistent"
    assert holdout_verdict(0.03, 0.01, 0.20) == "weak"
    assert holdout_verdict(0.03, -0.02, 0.001) == "reversed"


def test_context_builder_sanitize_and_leak_detection() -> None:
    cleaned, n = sanitize_goal("分析 2024-05-01 之后 600519.SH 的低波动因子")
    assert n == 2
    assert "2024" not in cleaned
    assert "600519" not in cleaned
    assert "[已移除]" in cleaned

    # research_strict 拦截日期、股票代码与 holdout 键名
    with pytest.raises(ContextLeakError):
        assert_no_leak("区间截至 2024-12-31", "research_strict")
    with pytest.raises(ContextLeakError):
        assert_no_leak("股票 600519.SH 表现好", "research_strict")
    with pytest.raises(ContextLeakError):
        assert_no_leak("查看 holdout 指标", "research_strict")

    # report 允许日期，但拦截股票代码
    assert_no_leak("留出集截至 2025-02-14", "report")
    with pytest.raises(ContextLeakError):
        assert_no_leak("包含股票 000001.SZ", "report")

    # ContextBuilder 正常组装 planner 与 coder 消息（且不触发泄漏）
    p_msgs = ContextBuilder.build_planner(goal="低波动 2024-01-01", k_hypotheses=2, horizon=5, sample_every=5)
    assert len(p_msgs) == 2
    assert "2024" not in (p_msgs[1].content or "")
    c_msgs = ContextBuilder.build_coder(
        statement="低波动溢价", rationale="彩票偏好", family="volatility", expected_sign=1
    )
    assert len(c_msgs) == 2
