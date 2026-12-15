"""LLM 结构化输出 Schema 注册表与 _schema_block 生成器（llm-router.md §3 & §6，agents.md §2）。"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

Family = Literal[
    "momentum",
    "reversal",
    "volatility",
    "liquidity",
    "volume_price",
    "intraday",
    "overnight",
    "size_proxy",
    "quality_proxy",
    "sentiment",
    "event",
    "other",
]

DSL_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {
        "open",
        "high",
        "low",
        "close",
        "volume",
        "amount",
        "turnover",
        "vwap",
        "ret",
        "news_sent",
        "news_cnt",
        "ann_sent",
        "ann_cnt",
        "alt_sent",
    }
)

REPORT_SECTION_IDS: tuple[str, ...] = (
    "summary",
    "setup",
    "hypotheses",
    "trials",
    "candidates",
    "holdout",
    "backtest",
    "failed",
    "evidence",
    "biases",
    "appendix",
)

ReportSectionId = Literal[
    "summary",
    "setup",
    "hypotheses",
    "trials",
    "candidates",
    "holdout",
    "backtest",
    "failed",
    "evidence",
    "biases",
    "appendix",
]


class HypothesisDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    statement: str = Field(min_length=4, max_length=200)
    rationale: str = Field(min_length=4, max_length=600)
    family: Family
    expected_sign: Literal[1, -1]
    fields_hint: list[str] = Field(default_factory=list, max_length=4)

    @field_validator("family", mode="before")
    @classmethod
    def _lower_family(cls, v: Any) -> Any:
        return v.lower() if isinstance(v, str) else v

    @field_validator("fields_hint")
    @classmethod
    def _validate_fields_hint(cls, v: list[str]) -> list[str]:
        out = [f.strip().lower() for f in v]
        invalid = [f for f in out if f not in DSL_ALLOWED_FIELDS]
        if invalid:
            raise ValueError(f"fields_hint 包含非法字段：{invalid}")
        return out


class PlanOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hypotheses: list[HypothesisDraft] = Field(min_length=1, max_length=10)
    notes: str = Field(default="", max_length=300)


class DraftOut(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expr: str = Field(max_length=400)
    explanation: str = Field(default="", max_length=300)


class CriticCommentItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=64)
    comment: str = Field(max_length=200)
    concerns: list[str] = Field(default_factory=list, max_length=3)


class CriticComments(BaseModel):
    model_config = ConfigDict(extra="forbid")

    comments: list[CriticCommentItem] = Field(default_factory=list)


class ReportSection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: ReportSectionId
    markdown: str = Field(max_length=6000)

    @field_validator("id", mode="before")
    @classmethod
    def _lower_id(cls, v: Any) -> Any:
        return v.lower() if isinstance(v, str) else v


class ReportDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=2, max_length=80)
    sections: list[ReportSection] = Field(min_length=1)


EXAMPLES: dict[type[BaseModel], dict[str, Any]] = {
    PlanOutput: {
        "hypotheses": [
            {
                "statement": "低波动股票未来一个持有期超额收益相对更高",
                "rationale": "散户彩票偏好推高高波动股票估值，后续存在均值回归",
                "family": "volatility",
                "expected_sign": 1,
                "fields_hint": ["ret"],
            }
        ],
        "notes": "避开已有试验，聚焦波动率族",
    },
    DraftOut: {
        "expr": "-ts_std(ret, 20)",
        "explanation": "近二十日收益率波动率取负号以表达低波动溢价",
    },
    CriticComments: {
        "comments": [
            {
                "key": "a1b2c3d4e5f6",
                "comment": "前后半段方向存在分歧，稳定性仍需关注。",
                "concerns": ["时变性", "换手偏高"],
            }
        ]
    },
    ReportDraft: {
        "title": "量化因子研究报告",
        "sections": [
            {"id": sid, "markdown": f"本节描述 {sid} 内容，引用 {{run:self.outcome}}。"} for sid in REPORT_SECTION_IDS
        ],
    },
}


def render_schema_block(schema_model: type[BaseModel]) -> str:
    """生成字节级稳定的 _schema_block（含 json 关键字、排序紧凑 schema 与示例）。"""
    schema_json = json.dumps(
        schema_model.model_json_schema(),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    example = EXAMPLES.get(schema_model)
    example_json = (
        json.dumps(example, sort_keys=True, separators=(",", ":"), ensure_ascii=False) if example is not None else "{}"
    )
    return (
        f"请只输出一个合法的 json 对象，不要输出任何其他文字。\njson schema：{schema_json}\njson 示例：{example_json}"
    )
