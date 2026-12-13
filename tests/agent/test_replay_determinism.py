"""Research Graph 回放确定性与 `ap research` CLI 离线冒烟测试（testing-and-evals.md §5.3）。"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from typer.testing import CliRunner

from alphapilot.cli.main import app
from tests.agent.conftest import build_harness, compliant_report_draft, make_planted_panel


async def _run_once(panel: Any) -> tuple[list[tuple[str, str]], str]:
    script = {
        "meta": {"name": "replay_det"},
        "planner": [
            {"tool_calls": [{"name": "data_describe", "args": {}}]},
            {
                "submit": {
                    "hypotheses": [
                        {
                            "statement": "低波动股票收益更稳健",
                            "rationale": "彩票偏好导致高波动溢价偏负",
                            "family": "volatility",
                            "expected_sign": 1,
                            "fields_hint": ["ret"],
                        }
                    ]
                }
            },
        ],
        "coder": [{"json": {"expr": "-ts_std(ret, 20)", "explanation": "低波动"}}],
        "critic": [{"json": {"comments": [{"key": "*", "comment": "逻辑稳健。"}]}}],
        "reporter": [{"json": compliant_report_draft("确定性回放报告")}],
    }
    h = build_harness(script, panel=panel)
    await h.start("测试确定性回放", run_id="run_fixed_001", target_candidates=1, max_plan_rounds=1)
    cands = [c for c in (await h.state()).values["candidates"] if c.eligible]
    assert len(cands) == 1
    key = cands[0].key
    await h.decide("holdout", "approve", selected_candidate_keys=[key], reason="确定性回放批准 holdout")
    await h.decide(
        "register",
        "approve",
        selected_candidate_keys=[key],
        names={key: "lowvol_det_20"},
        reason="确定性回放批准入库",
    )
    events_sig = [(e.node, e.event_type) for e in h.events()]
    report_md = str((await h.state()).values["report_md"])
    h.assert_invariants()
    return events_sig, report_md


async def test_replay_determinism_identical_events_and_report() -> None:
    """同一脚本在同一面板与相同 run_id 上跑两次，事件序列与渲染报告逐字节一致。"""
    panel = make_planted_panel(seed=303)
    ev1, md1 = await _run_once(panel)
    ev2, md2 = await _run_once(panel)
    assert ev1 == ev2
    # 剥离每次运行随机生成的 ULID（bt_...）后，报告内容必须逐字节一致
    norm1 = re.sub(r"bt_[0-9A-Z]{26}", "bt_<ULID>", md1)
    norm2 = re.sub(r"bt_[0-9A-Z]{26}", "bt_<ULID>", md2)
    assert norm1 == norm2


def test_cli_research_fake_synthetic_smoke(tmp_path: Path) -> None:
    """冒烟测试 `ap --json research "<goal>" --llm fake --synthetic --out <tmp>`。"""
    runner = CliRunner()
    res = runner.invoke(
        app,
        [
            "--json",
            "research",
            "低波动与短期反转因子探索",
            "--llm",
            "fake",
            "--synthetic",
            "--max-trials",
            "2",
            "--out",
            str(tmp_path),
        ],
    )
    assert res.exit_code == 0, res.output
    data = json.loads(res.stdout)
    assert data["run_id"].startswith("run_")
    assert data["n_trials"] == 2
    assert Path(data["manifest_path"]).exists()
    if data["status"] == "completed":
        assert data["report_path"] is not None
        assert Path(data["report_path"]).exists()
