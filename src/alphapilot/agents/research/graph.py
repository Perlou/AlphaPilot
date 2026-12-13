"""Research Graph 编排与编译（LangGraph StateGraph，agents.md §1.1）。

结构性隔离约束：从 `gate_holdout` 往后的任何节点（gate_holdout、holdout、backtest、
report、faithfulness、gate_register、register）均不存在通往 `plan` 或 `code` 的有向边。
"""

from __future__ import annotations

from typing import Any

from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph

from alphapilot.agents.common.deps import NodeDeps
from alphapilot.agents.research.nodes import (
    make_backtest_node,
    make_code_node,
    make_critic_node,
    make_evaluate_node,
    make_faithfulness_node,
    make_gate_holdout_node,
    make_gate_register_node,
    make_holdout_node,
    make_plan_node,
    make_register_node,
    make_report_node,
    make_validate_node,
)
from alphapilot.agents.research.state import ResearchState


def _route_plan(state: ResearchState) -> str:
    return state.get("plan_next") or "report"


def _route_code(state: ResearchState) -> str:
    return state.get("code_next") or "validate"


def _route_validate(state: ResearchState) -> str:
    return state.get("validate_next") or "critic"


def _route_critic(state: ResearchState) -> str:
    r = state.get("route")
    if r in ("revise", "next_hypothesis"):
        return "code"
    if r == "replan":
        return "plan"
    if r == "gate_holdout":
        return "gate_holdout"
    return "report"


def _route_gate_holdout(state: ResearchState) -> str:
    return "holdout" if state.get("gate_next") == "holdout" else "report"


def _route_faithfulness(state: ResearchState) -> str:
    nxt = state.get("faithfulness_next")
    if nxt == "report":
        return "report"
    if nxt == "gate_register":
        return "gate_register"
    return END


def _route_gate_register(state: ResearchState) -> str:
    return "register" if state.get("gate_next") == "register" else END


def build_research_graph(deps: NodeDeps, *, checkpointer: Any = None) -> Any:
    """编译 Research Graph（默认使用 MemorySaver；生产 M4 注入 AsyncPostgresSaver）。"""
    g: Any = StateGraph(ResearchState)

    g.add_node("plan", make_plan_node(deps))
    g.add_node("code", make_code_node(deps))
    g.add_node("validate", make_validate_node(deps))
    g.add_node("evaluate", make_evaluate_node(deps))
    g.add_node("critic", make_critic_node(deps))
    g.add_node("gate_holdout", make_gate_holdout_node(deps))
    g.add_node("holdout", make_holdout_node(deps))
    g.add_node("backtest", make_backtest_node(deps))
    g.add_node("report", make_report_node(deps))
    g.add_node("faithfulness", make_faithfulness_node(deps))
    g.add_node("gate_register", make_gate_register_node(deps))
    g.add_node("register", make_register_node(deps))

    # 探索阶段边
    g.add_edge(START, "plan")
    g.add_conditional_edges("plan", _route_plan, {"code": "code", "critic": "critic", "report": "report"})
    g.add_conditional_edges("code", _route_code, {"validate": "validate", "critic": "critic"})
    g.add_conditional_edges("validate", _route_validate, {"evaluate": "evaluate", "code": "code", "critic": "critic"})
    g.add_edge("evaluate", "critic")
    g.add_conditional_edges(
        "critic",
        _route_critic,
        {"code": "code", "plan": "plan", "gate_holdout": "gate_holdout", "report": "report"},
    )

    # 后置阶段边（严格单向隔离，永不回流到 plan 或 code）
    g.add_conditional_edges("gate_holdout", _route_gate_holdout, {"holdout": "holdout", "report": "report"})
    g.add_edge("holdout", "backtest")
    g.add_edge("backtest", "report")
    g.add_edge("report", "faithfulness")
    g.add_conditional_edges(
        "faithfulness",
        _route_faithfulness,
        {"report": "report", "gate_register": "gate_register", END: END},
    )
    g.add_conditional_edges("gate_register", _route_gate_register, {"register": "register", END: END})
    g.add_edge("register", END)

    cp = checkpointer if checkpointer is not None else MemorySaver()
    return g.compile(checkpointer=cp)
