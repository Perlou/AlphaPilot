"""Monitor Graph 拓扑组装与执行入口（agents.md §8.1，无 interrupt）。"""

from __future__ import annotations

from typing import Any, Literal, cast

from langgraph.graph import END, START, StateGraph
from langgraph.graph.state import CompiledStateGraph

from alphapilot.agents.monitor.nodes import make_monitor_nodes
from alphapilot.agents.monitor.state import MonitorDeps, MonitorState


def _route_after_collect(state: MonitorState) -> Literal["diagnose", "report"]:
    """无告警且无异常时跳过 diagnose/propose，直接生成“一切正常”日报。"""
    if state["alert_keys"]:
        return "diagnose"
    return "report"


def _route_after_faithfulness(state: MonitorState) -> Literal["report", "__end__"]:
    """faithfulness 不通过且未达到重写次数上限（<1）时回流 report 重写，否则结束。"""
    if not state["faithfulness_passed"] and state["status"] != "completed":
        return "report"
    return "__end__"


def build_monitor_graph(deps: MonitorDeps) -> CompiledStateGraph[Any, Any, Any, Any]:
    """构建并编译 Monitor Graph（无 interrupt，确定性兜底保证最终完成）。"""
    nodes = make_monitor_nodes(deps)
    graph: StateGraph[MonitorState] = StateGraph(MonitorState)
    graph.add_node("collect", nodes["collect"])
    graph.add_node("diagnose", nodes["diagnose"])
    graph.add_node("propose", nodes["propose"])
    graph.add_node("report", nodes["report"])
    graph.add_node("faithfulness", nodes["faithfulness"])

    graph.add_edge(START, "collect")
    graph.add_conditional_edges(
        "collect",
        _route_after_collect,
        {"diagnose": "diagnose", "report": "report"},
    )
    graph.add_edge("diagnose", "propose")
    graph.add_edge("propose", "report")
    graph.add_edge("report", "faithfulness")
    graph.add_conditional_edges(
        "faithfulness",
        _route_after_faithfulness,
        {"report": "report", END: END},
    )
    return graph.compile()


async def run_monitor_graph(
    deps: MonitorDeps,
    *,
    run_id: str,
    as_of: str,
    account: str,
    strategy_version_id: str,
) -> MonitorState:
    """一次性执行 Monitor Graph 并返回终态 MonitorState。"""
    compiled = build_monitor_graph(deps)
    initial: MonitorState = {
        "run_id": run_id,
        "as_of": as_of,
        "account": account,
        "strategy_version_id": strategy_version_id,
        "evidence": [],
        "alert_keys": [],
        "kill_switch_active": False,
        "production_factors": [],
        "valid_trading_dates": [],
        "recent_diagnosis_codes": [],
        "untrusted_alt_context": [],
        "diagnoses": [],
        "proposals": [],
        "approval_ids": [],
        "report_template": None,
        "report_md": None,
        "faithfulness_passed": False,
        "faithfulness_issues": [],
        "report_rewrites": 0,
        "status": "running",
        "errors": [],
    }
    return cast(MonitorState, await compiled.ainvoke(initial))
