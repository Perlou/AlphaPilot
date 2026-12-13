"""报告占位符语法、数值格式化与 FactStore（agents.md §6.1–§6.2）。"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any

PLACEHOLDER_RE = re.compile(
    r"\{\{\s*(?P<ns>[a-z]+):(?P<id>[A-Za-z0-9_\-]+)(?:\.(?P<field>[a-z0-9_.]+))?(?:\|(?P<fmt>[a-z0-9]+))?\s*\}\}"
)

_DEFAULT_FORMATS: dict[str, str] = {
    "p": "f3",
    "p_holm": "f3",
    "q_bh": "f3",
    "dsr": "f3",
    "ic": "f4",
    "ic_h1": "f4",
    "ic_h2": "f4",
    "icir": "f4",
    "t": "f2",
    "sr_std": "f4",
    "max_corr": "f3",
    "sharpe": "f2",
    "ann_ret": "pct2",
    "ann_vol": "pct2",
    "mdd": "pct2",
    "turnover": "pct2",
    "cost_drag": "pct2",
    "coverage": "pct1",
    "pos_ratio": "pct1",
    "llm_cost_usd": "f4",
    "n_trials": "int",
    "max_trials": "int",
    "n_hypotheses": "int",
    "n_candidates": "int",
    "n_eligible": "int",
    "n_periods": "int",
    "n_symbols": "int",
    "ledger_n": "int",
    "horizon": "int",
    "sample_every": "int",
}

_FAIL_REASON_ZH: dict[str, str] = {
    "dsl_invalid": "DSL 表达式语法或白名单校验未通过",
    "duplicate": "与全局账本已有试验规范等价（重复）",
    "lookahead_failed": "未通过前视偏差检测",
    "low_coverage": "可交易股票覆盖率低于阈值",
    "max_corr_exceeded": "与已有生产/已批准因子或本 run 候选相关性过高",
    "not_significant": "全局多重检验（Holm 与 BH）均不显著",
    "eval_error": "因子求值出错或有效 IC 期数不足",
    "n_grew": "复核时全局试验数增长导致不再显著",
    "budget_exhausted": "研究试验或 LLM 预算耗尽",
}


def format_value(value: Any, fmt: str | None = None, *, field_name: str = "") -> str:  # noqa: PLR0911, PLR0912
    """按格式码或字段默认精度格式化标量值。"""
    if value is None:
        return "N/A"
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (date, datetime)):
        return value.date().isoformat() if isinstance(value, datetime) else value.isoformat()
    if isinstance(value, str):
        return value

    eff_fmt = fmt or _DEFAULT_FORMATS.get(field_name.rsplit(".", 1)[-1])
    if isinstance(value, (int, float)):
        num = float(value)
        if not math.isfinite(num):
            return "N/A"
        if eff_fmt == "int":
            return str(round(num))
        if eff_fmt == "f2":
            return f"{num:.2f}"
        if eff_fmt == "f3":
            return f"{num:.3f}"
        if eff_fmt == "f4":
            return f"{num:.4f}"
        if eff_fmt == "pct1":
            return f"{num * 100:.1f}%"
        if eff_fmt == "pct2":
            return f"{num * 100:.2f}%"
        if eff_fmt == "bp":
            return f"{num * 10_000:.1f}bp"
        if eff_fmt == "sci":
            return f"{num:.2e}"
        if isinstance(value, int):
            return str(value)
        return f"{num:.4f}"
    return str(value)


def _walk_attr(obj: dict[str, Any], path: str) -> tuple[bool, Any]:
    cur: Any = obj
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _extract_numeric_values(obj: Any, out: list[float]) -> None:
    if isinstance(obj, bool) or obj is None:
        return
    if isinstance(obj, (int, float)):
        val = float(obj)
        if math.isfinite(val):
            out.append(val)
        return
    if isinstance(obj, dict):
        for v in obj.values():
            _extract_numeric_values(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _extract_numeric_values(v, out)


@dataclass
class FactStore:
    """只包含本 run 确定性事实的数据仓库，供占位符渲染与 faithfulness 校验共用。"""

    run: dict[str, Any] = field(default_factory=dict)
    ledger: dict[str, Any] = field(default_factory=dict)
    cfg: dict[str, Any] = field(default_factory=dict)
    snapshot: dict[str, Any] = field(default_factory=dict)
    trials: dict[str, dict[str, Any]] = field(default_factory=dict)
    candidates: dict[str, dict[str, Any]] = field(default_factory=dict)
    holdouts: dict[str, dict[str, Any]] = field(default_factory=dict)
    backtests: dict[str, dict[str, Any]] = field(default_factory=dict)
    hypotheses: list[dict[str, Any]] = field(default_factory=list)
    evidence_items: dict[str, dict[str, Any]] = field(default_factory=dict)
    known_biases: list[str] = field(default_factory=list)
    models_used: list[dict[str, Any]] = field(default_factory=list)
    manifest: dict[str, Any] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    holdout_declined_reason: str | None = None
    holdout_skipped: list[dict[str, Any]] = field(default_factory=list)

    def resolve_scalar(self, ns: str, item_id: str, field_path: str | None) -> tuple[bool, Any]:
        """按 (ns, id, field) 查找标量事实；找不到返回 (False, None)。"""
        if not field_path:
            return False, None
        ns_map: dict[str, dict[str, dict[str, Any]]] = {
            "trial": self.trials,
            "candidate": self.candidates,
            "holdout": self.holdouts,
            "backtest": self.backtests,
            "ev": self.evidence_items,
            "run": {"self": self.run},
            "ledger": {"global": self.ledger},
            "cfg": {
                "self": self.cfg,
                "split": self.cfg.get("split", {}) if isinstance(self.cfg.get("split"), dict) else {},
            },
            "snapshot": {"self": self.snapshot},
        }
        bucket = ns_map.get(ns)
        if bucket is None or item_id not in bucket:
            return False, None
        return _walk_attr(bucket[item_id], field_path)

    def resolve_table(self, name: str) -> str | None:
        if name == "trials":
            return self._table_trials()
        if name == "candidates":
            return self._table_candidates()
        if name == "holdout":
            return self._table_holdout()
        if name == "backtests":
            return self._table_backtests()
        if name == "failed_hypotheses":
            return self._table_failed_hypotheses()
        return None

    def resolve_block(self, name: str) -> str | None:
        if name == "evidence":
            return self._block_evidence()
        if name == "known_biases":
            return self._block_known_biases()
        if name == "negative_statement":
            return "本次研究未发现通过多重检验的因子。"
        if name == "manifest":
            return self._block_manifest()
        return None

    def known_dsl_exprs(self) -> set[str]:
        """返回本 run 中已登记的精确 DSL 表达式集合（仅这些允许在反引号中豁免数字扫描）。"""
        exprs: set[str] = set()
        for t in self.trials.values():
            if isinstance(t.get("expr"), str) and t["expr"]:
                exprs.add(t["expr"])
        for c in self.candidates.values():
            if isinstance(c.get("expr"), str) and c["expr"]:
                exprs.add(c["expr"])
        return exprs

    def number_pool(self) -> list[float]:
        """汇总本 run 所有确定性数值事实，供 faithfulness 的 verify_numbers 兜底核对。"""
        nums: list[float] = []
        for bucket in (
            self.run,
            self.ledger,
            self.cfg,
            self.snapshot,
            self.trials,
            self.candidates,
            self.holdouts,
            self.backtests,
            self.evidence_items,
            self.hypotheses,
        ):
            _extract_numeric_values(bucket, nums)
        return nums

    def _table_trials(self) -> str:
        if not self.trials:
            return "_本次研究未产生样本内试验记录。_"
        lines = [
            "| Trial ID | 表达式 | 状态 | Rank IC | ICIR | t 值 | p 值 | 覆盖率 | 前视检测 |",
            "|---|---|---|---|---|---|---|---|---|",
        ]
        for tid in sorted(self.trials.keys(), key=lambda x: int(x) if x.isdigit() else 0):
            t = self.trials[tid]
            lines.append(
                f"| {tid} | `{t.get('expr', '')}` | {t.get('status', '')} "
                f"| {format_value(t.get('ic'), 'f4')} | {format_value(t.get('icir'), 'f4')} "
                f"| {format_value(t.get('t'), 'f2')} | {format_value(t.get('p'), 'f3')} "
                f"| {format_value(t.get('coverage'), 'pct1')} | {format_value(t.get('lookahead_ok'))} |"
            )
        return "\n".join(lines)

    def _table_candidates(self) -> str:
        if not self.candidates:
            return "_无候选因子。_"
        lines = [
            "| Key | 表达式 | 可审批 | p_holm | q_bh | DSR | 最大相关 | Hard Fail |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for key, c in self.candidates.items():
            hf = ", ".join(c.get("hard_fail", [])) or "无"
            elig = "是" if not c.get("hard_fail") else "否"
            lines.append(
                f"| `{key}` | `{c.get('expr', '')}` | {elig} "
                f"| {format_value(c.get('p_holm'), 'f3')} | {format_value(c.get('q_bh'), 'f3')} "
                f"| {format_value(c.get('dsr'), 'f3')} | {format_value(c.get('max_corr'), 'f3')} | {hf} |"
            )
        return "\n".join(lines)

    def _table_holdout(self) -> str:
        if not self.holdouts:
            if self.holdout_declined_reason:
                return f"未进行 holdout（审批人拒绝或审批过期），原因：{self.holdout_declined_reason}"
            if self.holdout_skipped:
                parts = [f"`{it.get('key', '')}`（{it.get('reason', '')}）" for it in self.holdout_skipped]
                return "所选候选均被护栏跳过，未产生有效留出集结果：" + "；".join(parts)
            return "_本次研究未进入留出集检验阶段。_"
        lines = [
            "| Key | Holdout IC | ICIR | t 值 | p 值 | 判定 | 证据等级 | 污染标签 |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for key, ho in self.holdouts.items():
            lines.append(
                f"| `{key}` | {format_value(ho.get('ic'), 'f4')} | {format_value(ho.get('icir'), 'f4')} "
                f"| {format_value(ho.get('t'), 'f2')} | {format_value(ho.get('p'), 'f3')} "
                f"| {ho.get('verdict', '')} | {ho.get('evidence_level', 'PSEUDO_OOS')} "
                f"| {ho.get('contamination', 'unknown')} |"
            )
        return "\n".join(lines)

    def _table_backtests(self) -> str:
        if not self.backtests:
            return "_本次研究未执行回测。_"
        lines = [
            "| Backtest ID | 窗口 | 年化收益 | 年化波动 | 夏普 | 最大回撤 | 换手 | 成本拖累 |",
            "|---|---|---|---|---|---|---|---|",
        ]
        for btid, bt in self.backtests.items():
            lines.append(
                f"| `{btid}` | {bt.get('window', '')} "
                f"| {format_value(bt.get('ann_ret'), 'pct2')} | {format_value(bt.get('ann_vol'), 'pct2')} "
                f"| {format_value(bt.get('sharpe'), 'f2')} | {format_value(bt.get('mdd'), 'pct2')} "
                f"| {format_value(bt.get('turnover'), 'pct2')} | {format_value(bt.get('cost_drag'), 'pct2')} |"
            )
        return "\n".join(lines)

    def _table_failed_hypotheses(self) -> str:
        failed = [h for h in self.hypotheses if h.get("status") != "candidate"]
        if not failed:
            return "_无未通过假设。_"
        lines = ["| HID | 假设陈述 | 家族 | 失败原因 |", "|---|---|---|---|"]
        for h in failed:
            codes = h.get("fail_reasons", [])
            zh = "；".join(_FAIL_REASON_ZH.get(c, c) for c in codes) if codes else "未通过筛选"
            lines.append(f"| {h.get('hid', '')} | {h.get('statement', '')} | {h.get('family', '')} | {zh} |")
        return "\n".join(lines)

    def _block_evidence(self) -> str:
        lines: list[str] = []
        if self.snapshot.get("is_synthetic"):
            lines.append("> **警告**：当前数据快照为合成数据（`is_synthetic=true`），基于合成数据的因子禁止上线。")
        if self.holdouts:
            for key, ho in self.holdouts.items():
                lines.append(
                    f"- 候选 `{key}`：证据等级 `{ho.get('evidence_level', 'PSEUDO_OOS')}`，"
                    f"污染标签 `{ho.get('contamination', 'unknown')}`"
                    "（留出集数据在模型知识截止日或批准前已存在，不构成 TRUE_OOS）。"
                )
        else:
            lines.append("- 本次研究所有统计量仅覆盖样本内（`IS`），不构成样本外验证。")
        if self.models_used:
            models_str = "、".join(
                f"{m.get('model', '')}（cutoff={m.get('knowledge_cutoff') or 'unknown'}）" for m in self.models_used
            )
            lines.append(f"- 参与模型：{models_str}。")
        return "\n".join(lines)

    def _block_known_biases(self) -> str:
        items = list(self.known_biases) or [
            "使用当前成分股可能存在幸存者偏差",
            "收益口径采用 Sina 等比复权，成本按 A 股佣金、印花税与一手 100 股估算",
        ]
        return "\n".join(f"- {b}" for b in items)

    def _block_manifest(self) -> str:
        lines = [
            f"- Run ID：`{self.run.get('run_id', '')}`",
            f"- Snapshot ID：`{self.snapshot.get('id', '')}`"
            f"（合成数据：{format_value(self.snapshot.get('is_synthetic'))}）",
            f"- Outcome：`{self.run.get('outcome', '')}`",
            f"- LLM 总成本：${format_value(self.run.get('llm_cost_usd', 0.0), 'f4')}",
        ]
        if self.warnings:
            lines.append("- 警告列表：" + "；".join(self.warnings))
        return "\n".join(lines)
