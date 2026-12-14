"""另类数据纯计算内核（15:00 PIT 对齐、确定性情绪词典、日频宽表聚合、切片与 PIT-BM25 检索）。"""

from alphapilot.quant.alt.chunker import TextChunk, chunk_document, sanitize_alt_text
from alphapilot.quant.alt.panel_align import (
    ALT_DSL_FIELD_SET,
    ALT_DSL_FIELDS,
    ScoredEvent,
    align_events_to_panel,
    check_alt_truncation_equivalence,
)
from alphapilot.quant.alt.pit import (
    MARKET_CLOSE_CUTOFF,
    SHANGHAI_TZ,
    TimestampPrecision,
    cutoff_datetime_for_trade_date,
    map_effective_trade_date,
    normalize_published_at,
)
from alphapilot.quant.alt.retriever import PitBm25Retriever, RagHit, tokenize_zh_en
from alphapilot.quant.alt.sentiment import LexiconSentimentScorer, SentimentOutput

__all__ = [
    "ALT_DSL_FIELDS",
    "ALT_DSL_FIELD_SET",
    "MARKET_CLOSE_CUTOFF",
    "SHANGHAI_TZ",
    "LexiconSentimentScorer",
    "PitBm25Retriever",
    "RagHit",
    "ScoredEvent",
    "SentimentOutput",
    "TextChunk",
    "TimestampPrecision",
    "align_events_to_panel",
    "check_alt_truncation_equivalence",
    "chunk_document",
    "cutoff_datetime_for_trade_date",
    "map_effective_trade_date",
    "normalize_published_at",
    "sanitize_alt_text",
    "tokenize_zh_en",
]
