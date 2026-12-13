"""Research Graph 拓扑结构性隔离测试（agents.md §1.1 & testing-and-evals.md §5.3）。"""

from __future__ import annotations

from collections import deque

from tests.agent.conftest import build_harness


def _reachable(adj: dict[str, set[str]], start: str) -> set[str]:
    visited: set[str] = set()
    q: deque[str] = deque([start])
    while q:
        cur = q.popleft()
        for nxt in adj.get(cur, set()):
            if nxt not in visited:
                visited.add(nxt)
                q.append(nxt)
    return visited


def test_post_holdout_nodes_cannot_reach_plan_or_code() -> None:
    """编译后的图中，从 gate_holdout 往后的任何节点均不存在通往 plan 或 code 的路径。"""
    h = build_harness({"planner": [], "coder": [], "critic": [], "reporter": []})
    drawable = h.graph.get_graph()

    adj: dict[str, set[str]] = {}
    for edge in drawable.edges:
        adj.setdefault(edge.source, set()).add(edge.target)

    post_holdout_nodes = (
        "gate_holdout",
        "holdout",
        "backtest",
        "report",
        "faithfulness",
        "gate_register",
        "register",
    )
    forbidden_targets = {"plan", "code", "validate", "evaluate", "critic"}

    for node in post_holdout_nodes:
        reach = _reachable(adj, node)
        assert not (reach & forbidden_targets), f"节点 {node} 违反结构性隔离，可达：{reach & forbidden_targets}"

    # 同时确认前段主链完整连通
    assert "gate_holdout" in _reachable(adj, "plan")
    assert "register" in _reachable(adj, "gate_holdout")
