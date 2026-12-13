"""报告渲染、忠实性检查（faithfulness）与确定性兜底报告（agents.md §6.2–§6.4）。"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Literal

from alphapilot.agents.common.placeholders import PLACEHOLDER_RE, FactStore, format_value
from alphapilot.llm.schemas import REPORT_SECTION_IDS
from alphapilot.tools.ops import parse_number_with_scale

NEGATIVE_SENTENCE = "本次研究未发现通过多重检验的因子。"
NEGATIVE_OUTCOMES: frozenset[str] = frozenset({"negative_budget", "negative_exhausted", "llm_unavailable"})

_SECTION_TAG_RE = re.compile(r"<!--\s*section:([a-z_]+)\s*-->")
_HEADING_NUM_RE = re.compile(r"(?m)^\s*#{1,6}\s+\d+(?:\.\d+)*\.?\s+")
_LIST_MARKER_RE = re.compile(r"(?m)^\s*\d+\.\s+")
_ISO_DATE_RE = re.compile(r"\b(?:19|20)\d{2}[-/]\d{1,2}(?:[-/]\d{1,2})?\b")
_EVIDENCE_ID_RE = re.compile(r"\bev:[a-z_]+:[A-Za-z0-9_.\-:]+\b")
_CODE_ID_RE = re.compile(r"\b(?:[036]\d{5}|(?:43|83|87|92)\d{4})(?:\.(?:SH|SZ|BJ|SSE|SZSE|BSE))?\b")
_NUM_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_])([+-]?\d{1,3}(?:,\d{3})+(?:\.\d+)?|[+-]?\d+(?:\.\d+)?)(?:[eE]([+-]?\d+))?(%|bps|bp|万|亿)?"
)
_CHINESE_NUMERAL_RE = re.compile(r"[零一二两三四五六七八九十百千万亿]+(?:次|个|只|天|日|周|月|年|倍|项|条|篇)")
_PROVENANCE_NS: frozenset[str] = frozenset({"trial", "candidate", "holdout", "backtest"})

_SECTION_TITLES: dict[str, str] = {
    "summary": "摘要",
    "setup": "研究目标与设置",
    "hypotheses": "假设清单",
    "trials": "试验与多重检验",
    "candidates": "候选因子",
    "holdout": "留出集检验",
    "backtest": "回测（成本后）",
    "failed": "未通过的假设及原因",
    "evidence": "证据等级与污染警告",
    "biases": "已知偏差",
    "appendix": "附录",
}


@dataclass(frozen=True)
class FaithfulnessIssue:
    """单条忠实性检查问题（block 级别 F_* 会阻断提交审批，warn 级别 W_* 仅记录）。"""

    code: str
    detail: str = ""
    severity: Literal["block", "warn"] = "block"

    def format_str(self) -> str:
        return f"{self.code}: {self.detail}" if self.detail else self.code


@dataclass
class RenderResult:
    md: str
    resolved: dict[str, str] = field(default_factory=dict)
    unresolved: list[str] = field(default_factory=list)


def render_report(template: str, facts: FactStore, *, plain: bool = False) -> RenderResult:
    """将带占位符的报告模板渲染为 Markdown。

    默认对 trial/candidate/holdout/backtest 的数值字段输出 `ap://` 溯源链接；
    导出纯文本 `.md` 时传 `plain=True` 剥离链接。
    """
    resolved: dict[str, str] = {}
    unresolved: list[str] = []

    def _replace(match: re.Match[str]) -> str:
        ns = match.group("ns")
        item_id = match.group("id")
        field_path = match.group("field")
        fmt = match.group("fmt")
        full_key = f"{ns}:{item_id}" + (f".{field_path}" if field_path else "")

        if ns == "table":
            table_md = facts.resolve_table(item_id)
            if table_md is None:
                unresolved.append(full_key)
                return match.group(0)
            resolved[full_key] = table_md
            return table_md

        if ns == "block":
            block_md = facts.resolve_block(item_id)
            if block_md is None:
                unresolved.append(full_key)
                return match.group(0)
            resolved[full_key] = block_md
            return block_md

        found, val = facts.resolve_scalar(ns, item_id, field_path)
        if not found:
            unresolved.append(full_key)
            return match.group(0)

        formatted = format_value(val, fmt, field_name=field_path or "")
        if not plain and ns in _PROVENANCE_NS and isinstance(val, (int, float)) and not isinstance(val, bool):
            out = f"[{formatted}](ap://{ns}/{item_id}?field={field_path})"
        else:
            out = formatted
        resolved[full_key] = out
        return out

    rendered = PLACEHOLDER_RE.sub(_replace, template)
    return RenderResult(md=rendered, resolved=resolved, unresolved=unresolved)


def _strip_known_dsl_code_spans(text: str, known_dsl: set[str]) -> str:
    """仅豁免 FactStore 中已登记的精确 DSL 表达式反引号片段（agents.md §6.3）。"""
    if not known_dsl:
        return text

    def _repl(match: re.Match[str]) -> str:
        inner = match.group(1)
        if inner in known_dsl:
            return " "
        return match.group(0)

    return re.sub(r"`([^`\n]+)`", _repl, text)


def _strip_prose_for_number_scan(template: str, known_dsl: set[str]) -> str:
    # 1. 移除占位符与 section 注释
    text = PLACEHOLDER_RE.sub(" ", template)
    text = _SECTION_TAG_RE.sub(" ", text)
    # 2. 仅移除已登记的精确 DSL 表达式反引号片段
    text = _strip_known_dsl_code_spans(text, known_dsl)
    # 3. 移除标题编号、列表编号、日期、证据 ID 与股票代码
    text = _HEADING_NUM_RE.sub(" ", text)
    text = _LIST_MARKER_RE.sub(" ", text)
    text = _ISO_DATE_RE.sub(" ", text)
    text = _EVIDENCE_ID_RE.sub(" ", text)
    return _CODE_ID_RE.sub(" ", text)


def _missing_sections(template: str, required_sections: Sequence[str]) -> list[str]:
    found_tags = set(_SECTION_TAG_RE.findall(template))
    missing: list[str] = []
    for sid in required_sections:
        if sid in found_tags:
            continue
        title = _SECTION_TITLES.get(sid, sid)
        if f"## {title}" not in template and f"### {title}" not in template:
            missing.append(sid)
    return missing


def check_faithfulness(
    template: str,
    facts: FactStore,
    *,
    required_sections: Sequence[str] = REPORT_SECTION_IDS,
) -> list[FaithfulnessIssue]:
    """执行 agents.md §6.3 全部 5 项忠实性检查。"""
    issues: list[FaithfulnessIssue] = []

    # 1. 占位符必须全部能解析
    rendered = render_report(template, facts, plain=True)
    issues.extend(FaithfulnessIssue(code="F_UNRESOLVED", detail=k, severity="block") for k in rendered.unresolved)

    # 2. 必需章节必须全部出现
    issues.extend(
        FaithfulnessIssue(code="F_MISSING_SECTION", detail=sid, severity="block")
        for sid in _missing_sections(template, required_sections)
    )

    # 3. 阴性结论固定声明句不能被删除
    outcome = str(facts.run.get("outcome") or "")
    if outcome in NEGATIVE_OUTCOMES and NEGATIVE_SENTENCE not in rendered.md:
        issues.append(FaithfulnessIssue(code="F_NEGATIVE_REMOVED", detail="缺少固定阴性结论声明句", severity="block"))

    # 4. verify_numbers 兜底：检查手写数字是否都在 FactStore 数字池内
    prose = _strip_prose_for_number_scan(template, facts.known_dsl_exprs())
    pool = facts.number_pool()
    for match in _NUM_TOKEN_RE.finditer(prose):
        scaled, raw, half_ulp = parse_number_with_scale(match)
        eff_tol = half_ulp + 1e-12
        matched = any(abs(scaled - ref) <= eff_tol for ref in pool)
        if not matched and raw != scaled:
            matched = any(abs(raw - ref) <= 1e-12 for ref in pool)
        if not matched:
            issues.append(FaithfulnessIssue(code="F_UNSOURCED_NUMBER", detail=match.group(0), severity="block"))
        else:
            issues.append(FaithfulnessIssue(code="W_LITERAL_NUMBER", detail=match.group(0), severity="warn"))

    # 5. 中文数字加量词启发式警告
    issues.extend(
        FaithfulnessIssue(code="W_CHINESE_NUMERAL", detail=cm.group(0), severity="warn")
        for cm in _CHINESE_NUMERAL_RE.finditer(prose)
    )

    return issues


def render_fallback_report(facts: FactStore) -> str:
    """确定性兜底报告模板：全部数字均来自占位符/表格/块，天然满足 faithfulness 检查。"""
    outcome = str(facts.run.get("outcome") or "")
    summary_first = "{{block:negative_statement}}" if outcome in NEGATIVE_OUTCOMES else "本次研究已完成既定探索流程。"
    hyp_lines = [
        f"- **H{h.get('hid', '')}**（{h.get('family', '')}）：{h.get('statement', '')}" for h in facts.hypotheses
    ]
    hyp_body = "\n".join(hyp_lines) if hyp_lines else "_本次研究未生成有效假设。_"

    sections: list[tuple[str, str]] = [
        (
            "summary",
            f"{summary_first}\n\n本次研究共完成 {{{{run:self.n_trials}}}} 次样本内试验"
            "（项目全局累计 {{ledger:global.n_trials}} 次），当前结论为 `{{run:self.outcome}}`。",
        ),
        (
            "setup",
            "- 研究目标：{{run:self.goal}}\n"
            "- 数据快照：`{{snapshot:self.id}}`"
            "（股票数 {{snapshot:self.n_symbols}}，合成数据：{{snapshot:self.is_synthetic}}）\n"
            "- 评估设置：持有期 {{cfg:self.horizon}} 交易日，采样间隔 {{cfg:self.sample_every}} 交易日\n"
            "- 预算使用：试验 {{run:self.n_trials}} / {{run:self.max_trials}}，LLM 费用 ${{run:self.llm_cost_usd|f4}}",
        ),
        ("hypotheses", hyp_body),
        ("trials", "{{table:trials}}"),
        ("candidates", "{{table:candidates}}"),
        ("holdout", "{{table:holdout}}"),
        ("backtest", "{{table:backtests}}"),
        ("failed", "{{table:failed_hypotheses}}"),
        ("evidence", "{{block:evidence}}"),
        ("biases", "{{block:known_biases}}"),
        ("appendix", "{{block:manifest}}"),
    ]

    parts = [f"# 量化因子研究报告（{facts.run.get('run_id', '')}）", ""]
    for sid, body in sections:
        parts.append(f"<!-- section:{sid} -->")
        parts.append(f"## {_SECTION_TITLES[sid]}")
        parts.append("")
        parts.append(body)
        parts.append("")
    return "\n".join(parts)
