"""Point-in-Time BM25 研报检索引擎（先物理过滤 <= as_of，再在可见语料子集上动态算 IDF，严守 R1）。"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from alphapilot.quant.alt.chunker import TextChunk
from alphapilot.quant.alt.pit import SHANGHAI_TZ

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")


def tokenize_zh_en(text: str) -> list[str]:
    """零外部依赖的中英文混合分词器：英文/数字词 + 中文 2-gram / 3-gram（短词补单字）。"""
    lower = text.lower()
    tokens: list[str] = _ASCII_TOKEN_RE.findall(lower)
    for run in _CJK_RUN_RE.findall(lower):
        length = len(run)
        if length == 1:
            tokens.append(run)
            continue
        tokens.extend(run[i : i + 2] for i in range(length - 1))
        tokens.extend(run[i : i + 3] for i in range(length - 2))
    return tokens


@dataclass(frozen=True)
class RagHit:
    """Point-in-Time 检索命中条目。"""

    chunk_id: str
    doc_id: str
    score: float
    content: str
    published_at: datetime
    effective_trade_date: date | None
    symbol: str | None
    doc_type: str
    is_synthetic: bool
    title: str = ""


class PitBm25Retriever:
    """内存 Point-in-Time BM25 检索器。

    关键防泄漏保证：
    1. 每次查询先严格过滤 `published_at <= as_of`（以及可选 `effective_trade_date <= as_of_trade_date`）；
    2. 文档频次 DF、平均长度 avgdl 与 IDF **仅在过滤后的可见子集上动态计算**，
       向索引库追加任意 `published_at > as_of` 的未来文档，历史查询的命中集合、排序与分数误差为 0。
    """

    def __init__(self, chunks: Sequence[TextChunk] = ()) -> None:
        self._chunks: list[TextChunk] = []
        self._tokens: list[Counter[str]] = []
        self._lengths: list[int] = []
        self.add_chunks(chunks)

    def add_chunks(self, chunks: Sequence[TextChunk]) -> None:
        existing = {c.chunk_id for c in self._chunks}
        for c in chunks:
            if c.chunk_id in existing:
                continue
            if c.published_at.tzinfo is None or c.published_at.utcoffset() is None:
                raise ValueError(f"切片 {c.chunk_id} 的 published_at 缺少时区信息")
            toks = tokenize_zh_en(c.content)
            self._chunks.append(c)
            self._tokens.append(Counter(toks))
            self._lengths.append(len(toks))
            existing.add(c.chunk_id)

    @property
    def total_chunks(self) -> int:
        return len(self._chunks)

    def search(  # noqa: PLR0912
        self,
        query: str,
        *,
        as_of: datetime,
        as_of_trade_date: date | None = None,
        symbol: str | None = None,
        doc_types: Sequence[str] | None = None,
        top_k: int = 5,
        k1: float = 1.5,
        b: float = 0.75,
    ) -> list[RagHit]:
        """按 Point-in-Time 约束检索最相关研报切片。"""
        if as_of.tzinfo is None or as_of.utcoffset() is None:
            raise ValueError("as_of 必须包含明确时区信息（拒绝 naive datetime）")
        if top_k <= 0:
            return []

        as_of_cn = as_of.astimezone(SHANGHAI_TZ)
        allowed_types = frozenset(doc_types) if doc_types is not None else None
        q_tokens = tokenize_zh_en(query)
        if not q_tokens:
            return []

        # Step 1: 物理过滤可见切片子集（严禁任何未来切片进入统计）
        visible_indices: list[int] = []
        for idx, chunk in enumerate(self._chunks):
            if chunk.published_at.astimezone(SHANGHAI_TZ) > as_of_cn:
                continue
            if as_of_trade_date is not None and (
                chunk.effective_trade_date is None or chunk.effective_trade_date > as_of_trade_date
            ):
                continue
            if symbol is not None and chunk.symbol != symbol:
                continue
            if allowed_types is not None and chunk.doc_type not in allowed_types:
                continue
            visible_indices.append(idx)

        n_docs = len(visible_indices)
        if n_docs == 0:
            return []

        # Step 2: 仅基于可见子集计算 avgdl 与 DF/IDF
        avgdl = sum(self._lengths[i] for i in visible_indices) / n_docs
        if avgdl <= 0.0:
            return []

        q_unique = tuple(dict.fromkeys(q_tokens))
        df: dict[str, int] = dict.fromkeys(q_unique, 0)
        for i in visible_indices:
            tc = self._tokens[i]
            for t in q_unique:
                if t in tc:
                    df[t] += 1

        idf: dict[str, float] = {t: math.log((n_docs - df[t] + 0.5) / (df[t] + 0.5) + 1.0) for t in q_unique}

        # Step 3: BM25 打分与确定性排序
        scored: list[tuple[float, float, str, TextChunk]] = []
        for i in visible_indices:
            tc = self._tokens[i]
            dl = self._lengths[i]
            score = 0.0
            for t in q_tokens:
                tf = tc.get(t, 0)
                if tf == 0:
                    continue
                num = tf * (k1 + 1.0)
                den = tf + k1 * (1.0 - b + b * dl / avgdl)
                score += idf[t] * (num / den)
            if score > 0.0:
                chunk = self._chunks[i]
                scored.append((score, chunk.published_at.timestamp(), chunk.chunk_id, chunk))

        scored.sort(key=lambda item: (-item[0], -item[1], item[2]))
        return [
            RagHit(
                chunk_id=c.chunk_id,
                doc_id=c.doc_id,
                score=round(s, 6),
                content=c.content,
                published_at=c.published_at,
                effective_trade_date=c.effective_trade_date,
                symbol=c.symbol,
                doc_type=c.doc_type,
                is_synthetic=c.is_synthetic,
                title=c.title,
            )
            for s, _, _, c in scored[:top_k]
        ]
