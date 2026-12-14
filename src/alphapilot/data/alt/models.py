"""另类数据领域模型（AltDocument / SentimentRecord / AltCorpus），严守 R2。"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal

from alphapilot.quant.alt.chunker import sanitize_alt_text
from alphapilot.quant.alt.pit import TimestampPrecision, normalize_published_at

AltDocType = Literal["news", "announcement", "report"]

ALT_KNOWN_BIASES: tuple[str, ...] = (
    "另类数据覆盖偏差：新闻与研报覆盖度显著偏向大市值与热门个股，中小市值覆盖稀疏",
    "卖方乐观偏差：研报文本与评级天然偏向正面，中性表达往往隐含下调预期",
    "时间精度保守延后：仅含发布日期无精确时刻的条目统一按当日 15:00:01 顺延至下一交易日",
)

ALT_LLM_SCORER_BIAS: str = (
    "事后 LLM 情绪标注污染风险：历史新闻/公告由具有事后知识的 LLM 批量打分，可能隐含事件结果知识泄漏"
)


def make_doc_id(
    *,
    source: str,
    doc_type: AltDocType,
    symbol: str | None,
    published_at: datetime,
    title: str,
) -> str:
    """基于来源、类型、标的、发布时间与标题生成稳定幂等主键 `altdoc_<24hex>`。"""
    norm_ts = normalize_published_at(published_at).isoformat()
    raw = f"{source}|{doc_type}|{symbol or ''}|{norm_ts}|{title.strip()}"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]
    return f"altdoc_{digest}"


@dataclass(frozen=True)
class AltDocument:
    """归一化后的单条另类文档（新闻 / 公告 / 研报）。"""

    doc_id: str
    doc_type: AltDocType
    source: str
    symbol: str | None
    title: str
    body: str
    published_at: datetime
    timestamp_precision: TimestampPrecision = "exact"
    effective_trade_date: date | None = None
    is_synthetic: bool = False
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def create(
        cls,
        *,
        doc_type: AltDocType,
        source: str,
        symbol: str | None,
        title: str,
        body: str,
        published_at: datetime | date,
        timestamp_precision: TimestampPrecision = "exact",
        effective_trade_date: date | None = None,
        is_synthetic: bool = False,
        metadata: dict[str, Any] | None = None,
    ) -> AltDocument:
        clean_title = sanitize_alt_text(title, max_len=300)
        clean_body = sanitize_alt_text(body, max_len=8000)
        norm_dt = normalize_published_at(published_at, precision=timestamp_precision)
        doc_id = make_doc_id(
            source=source,
            doc_type=doc_type,
            symbol=symbol,
            published_at=norm_dt,
            title=clean_title,
        )
        return cls(
            doc_id=doc_id,
            doc_type=doc_type,
            source=source,
            symbol=symbol,
            title=clean_title,
            body=clean_body,
            published_at=norm_dt,
            timestamp_precision=timestamp_precision,
            effective_trade_date=effective_trade_date,
            is_synthetic=is_synthetic,
            metadata=dict(metadata) if metadata else {},
        )


@dataclass(frozen=True)
class SentimentRecord:
    """持久化情绪打分记录（支持同一文档多个 scorer_id 并存）。"""

    doc_id: str
    scorer_id: str
    score: float
    confidence: float
    event_tags: tuple[str, ...]
    uses_llm: bool
    model_id: str | None = None
    knowledge_cutoff: date | None = None
    scored_at: datetime | None = None
