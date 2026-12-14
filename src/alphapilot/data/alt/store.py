"""另类数据本地 Parquet 持久化、情绪宽表挂载与 PIT-RAG 索引构建（严守 R2）。"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path

import pandas as pd

from alphapilot.data.alt.models import (
    ALT_KNOWN_BIASES,
    ALT_LLM_SCORER_BIAS,
    AltDocument,
    SentimentRecord,
)
from alphapilot.data.panel import FactorPanel
from alphapilot.quant.alt.chunker import TextChunk, chunk_document
from alphapilot.quant.alt.panel_align import ScoredEvent, align_events_to_panel
from alphapilot.quant.alt.pit import SHANGHAI_TZ, map_effective_trade_date
from alphapilot.quant.alt.retriever import PitBm25Retriever
from alphapilot.quant.alt.sentiment import LexiconSentimentScorer


def score_documents_lexicon(
    documents: Sequence[AltDocument],
    *,
    scorer: LexiconSentimentScorer | None = None,
    scored_at: datetime | None = None,
) -> list[SentimentRecord]:
    """使用确定性金融词典为新闻/公告/研报批量打分（零 LLM、100% 可复现）。"""
    sc = scorer if scorer is not None else LexiconSentimentScorer()
    out: list[SentimentRecord] = []
    for doc in documents:
        res = sc.score(doc.title, doc.body, doc_type=doc.doc_type)
        out.append(
            SentimentRecord(
                doc_id=doc.doc_id,
                scorer_id=res.scorer_id,
                score=res.score,
                confidence=res.confidence,
                event_tags=res.event_tags,
                uses_llm=False,
                model_id=None,
                knowledge_cutoff=None,
                scored_at=scored_at,
            )
        )
    return out


def build_alt_chunks(
    documents: Sequence[AltDocument],
    *,
    calendar: Sequence[date] | None = None,
    chunk_size: int = 400,
    overlap: int = 60,
) -> list[TextChunk]:
    """将文档集合切分为不可变 PIT TextChunk 列表。"""
    chunks: list[TextChunk] = []
    for doc in documents:
        eff_d = doc.effective_trade_date
        if eff_d is None and calendar is not None:
            eff_d = map_effective_trade_date(doc.published_at, calendar, precision=doc.timestamp_precision)
        chunks.extend(
            chunk_document(
                doc_id=doc.doc_id,
                title=doc.title,
                body=doc.body,
                published_at=doc.published_at,
                effective_trade_date=eff_d,
                symbol=doc.symbol,
                doc_type=doc.doc_type,
                is_synthetic=doc.is_synthetic,
                chunk_size=chunk_size,
                overlap=overlap,
            )
        )
    return chunks


def build_pit_retriever(
    documents: Sequence[AltDocument],
    *,
    calendar: Sequence[date] | None = None,
) -> PitBm25Retriever:
    """从文档列表一键构造内存 PIT-BM25 检索引擎。"""
    return PitBm25Retriever(build_alt_chunks(documents, calendar=calendar))


def attach_alt_sentiment_to_panel(
    panel: FactorPanel,
    documents: Sequence[AltDocument],
    scores: Sequence[SentimentRecord],
    *,
    ann_weight: float = 1.5,
) -> tuple[FactorPanel, tuple[str, ...]]:
    """将对齐后的新闻/公告情绪宽表挂载至 FactorPanel，并返回应追加的 known_biases 列表。

    诚实性约束：
    - 若任何情绪文档为合成数据，结果面板的 `is_synthetic` 自动置为 True（原则六）；
    - 自动返回覆盖偏差、乐观偏差、粗时间戳偏差，并在 `uses_llm=True` 时追加 LLM 事后污染偏差（原则四/七）。
    """
    score_by_doc = {s.doc_id: s for s in scores}
    events: list[ScoredEvent] = []
    any_synthetic = panel.is_synthetic
    any_llm = False

    for doc in documents:
        if doc.is_synthetic:
            any_synthetic = True
        sc = score_by_doc.get(doc.doc_id)
        if sc is None or doc.symbol is None:
            continue
        if sc.uses_llm:
            any_llm = True
        events.append(
            ScoredEvent(
                symbol=doc.symbol,
                doc_type=doc.doc_type,
                published_at=doc.published_at,
                score=sc.score,
                confidence=sc.confidence,
                timestamp_precision=doc.timestamp_precision,
            )
        )

    alt_frames = align_events_to_panel(events, panel.dates, panel.codes, ann_weight=ann_weight)
    biases = list(ALT_KNOWN_BIASES)
    if any_llm:
        biases.append(ALT_LLM_SCORER_BIAS)

    merged_notes = list(panel.notes)
    for b in biases:
        if b not in merged_notes:
            merged_notes.append(b)

    new_panel = replace(
        panel,
        is_synthetic=any_synthetic,
        notes=merged_notes,
        alt_fields={**panel.alt_fields, **alt_frames},
    )
    return new_panel, tuple(biases)


def save_alt_documents_parquet(documents: Sequence[AltDocument], path: Path) -> Path:
    """将另类文档保存为 Parquet（含时区安全 ISO 字段与 JSON metadata）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "doc_id": d.doc_id,
            "doc_type": d.doc_type,
            "source": d.source,
            "symbol": d.symbol or "",
            "title": d.title,
            "body": d.body,
            "published_at": d.published_at.astimezone(SHANGHAI_TZ).isoformat(),
            "timestamp_precision": d.timestamp_precision,
            "effective_trade_date": d.effective_trade_date.isoformat() if d.effective_trade_date else "",
            "is_synthetic": bool(d.is_synthetic),
            "metadata_json": json.dumps(d.metadata, ensure_ascii=False, sort_keys=True),
        }
        for d in documents
    ]
    df = pd.DataFrame(rows)
    df.to_parquet(path, index=False)
    return path


def load_alt_documents_parquet(path: Path) -> list[AltDocument]:
    """从 Parquet 读取另类文档列表。"""
    if not path.exists():
        return []
    df = pd.read_parquet(path)
    docs: list[AltDocument] = []
    for _, r in df.iterrows():
        eff_raw = str(r["effective_trade_date"]).strip()
        sym_raw = str(r["symbol"]).strip()
        meta_raw = str(r["metadata_json"]).strip()
        docs.append(
            AltDocument(
                doc_id=str(r["doc_id"]),
                doc_type=r["doc_type"],
                source=str(r["source"]),
                symbol=sym_raw or None,
                title=str(r["title"]),
                body=str(r["body"]),
                published_at=datetime.fromisoformat(str(r["published_at"])),
                timestamp_precision=r["timestamp_precision"],
                effective_trade_date=date.fromisoformat(eff_raw) if eff_raw else None,
                is_synthetic=bool(r["is_synthetic"]),
                metadata=json.loads(meta_raw) if meta_raw else {},
            )
        )
    return docs


def save_sentiment_parquet(scores: Sequence[SentimentRecord], path: Path) -> Path:
    """将情绪打分记录保存为 Parquet。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    rows = [
        {
            "doc_id": s.doc_id,
            "scorer_id": s.scorer_id,
            "score": float(s.score),
            "confidence": float(s.confidence),
            "event_tags_json": json.dumps(list(s.event_tags), ensure_ascii=False),
            "uses_llm": bool(s.uses_llm),
            "model_id": s.model_id or "",
            "knowledge_cutoff": s.knowledge_cutoff.isoformat() if s.knowledge_cutoff else "",
            "scored_at": s.scored_at.isoformat() if s.scored_at else "",
        }
        for s in scores
    ]
    pd.DataFrame(rows).to_parquet(path, index=False)
    return path


def load_sentiment_parquet(path: Path) -> list[SentimentRecord]:
    """从 Parquet 读取情绪打分记录。"""
    if not path.exists():
        return []
    df = pd.read_parquet(path)
    out: list[SentimentRecord] = []
    for _, r in df.iterrows():
        kc = str(r["knowledge_cutoff"]).strip()
        sa = str(r["scored_at"]).strip()
        mid = str(r["model_id"]).strip()
        out.append(
            SentimentRecord(
                doc_id=str(r["doc_id"]),
                scorer_id=str(r["scorer_id"]),
                score=float(r["score"]),
                confidence=float(r["confidence"]),
                event_tags=tuple(json.loads(str(r["event_tags_json"]))),
                uses_llm=bool(r["uses_llm"]),
                model_id=mid or None,
                knowledge_cutoff=date.fromisoformat(kc) if kc else None,
                scored_at=datetime.fromisoformat(sa) if sa else None,
            )
        )
    return out
