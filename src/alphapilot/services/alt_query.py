"""面向 API 与 Web 控制台的 M8 另类数据只读查询与 Point-in-Time 研报检索服务。

架构约束（R9）：
- 本模块被 `alphapilot.api` 导入，因此严禁导入 `quant`、`data`、`trading`、`llm`、`tools`、`agents`、`pipeline`。
- PIT-BM25 重排逻辑采用纯标准库实现，先在 SQL 层按 `published_at <= :as_of_utc` 硬截断，
  再仅基于可见切片子集动态计算 DF/IDF，数学上杜绝任何未来词频泄漏。
"""

from __future__ import annotations

import math
import re
from collections import Counter
from collections.abc import Sequence
from datetime import UTC, date, datetime, time
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from alphapilot.core.clock import CN_TZ, Clock, SystemClock
from alphapilot.services.errors import ValidationServiceError

_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_WS_RE = re.compile(r"[ \t]+")

_VALID_DOC_TYPES = frozenset({"news", "announcement", "report"})

_BASE_ALT_BIASES: tuple[str, ...] = (
    "alt_coverage_bias: 新闻与研报覆盖度偏向大市值与热门标的",
    "alt_sellside_optimism_bias: 卖方研报与评级存在系统性乐观倾斜",
)
_DATE_ONLY_BIAS = "alt_date_only_lag_bias: 仅含日期无时刻的条目已保守顺延至下一交易日（15:00+08:00 截断）"
_LLM_SCORER_BIAS = "alt_llm_hindsight_contamination: 历史情绪包含 LLM 事后标注，存在模型知识截止日前的潜在污染"


def _sanitize_excerpt(raw: str, max_len: int = 400) -> str:
    cleaned = _CONTROL_CHAR_RE.sub("", raw)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = _MULTI_WS_RE.sub(" ", cleaned).strip()
    return cleaned[:max_len] if len(cleaned) > max_len else cleaned


def _tokenize_pit(text_str: str) -> list[str]:
    lowered = text_str.lower()
    tokens: list[str] = _ASCII_TOKEN_RE.findall(lowered)
    for run in _CJK_RUN_RE.findall(lowered):
        n = len(run)
        if n == 1:
            tokens.append(run)
            continue
        tokens.extend(run[i : i + 2] for i in range(n - 1))
        tokens.extend(run[i : i + 3] for i in range(n - 2))
    return tokens


def _parse_pit_as_of(raw: str | None, *, now_utc: datetime) -> datetime:
    """解析 PIT 截止时间（返回 Asia/Shanghai 带时区 datetime，且严格不晚于 now）。"""
    now_cn = now_utc.astimezone(CN_TZ)
    if raw is None or not raw.strip():
        return now_cn
    cleaned = raw.strip()
    try:
        if len(cleaned) == 10 and cleaned[4] == "-" and cleaned[7] == "-":
            d = date.fromisoformat(cleaned)
            dt = datetime.combine(d, time(15, 0, 0), tzinfo=CN_TZ)
        else:
            parsed = datetime.fromisoformat(cleaned)
            if parsed.tzinfo is None:
                raise ValidationServiceError("as_of 时间戳必须显式包含时区（例如 +08:00 或 Z）")
            dt = parsed.astimezone(CN_TZ)
    except ValueError as exc:
        raise ValidationServiceError(f"无效的 as_of 时间格式：{raw!r}") from exc

    if dt > now_cn:
        raise ValidationServiceError("请求截止时间晚于当前时刻，禁止穿越检索未来文档")
    return dt


def rank_visible_chunks_bm25(
    query: str,
    rows: Sequence[dict[str, Any]],
    *,
    top_k: int = 5,
    k1: float = 1.5,
    b: float = 0.75,
) -> list[dict[str, Any]]:
    """在已按 published_at <= as_of 过滤的可见切片子集上执行动态 IDF PIT-BM25 排序。"""
    q_tokens = _tokenize_pit(query)
    if not q_tokens or not rows:
        return []

    doc_tfs: list[Counter[str]] = []
    doc_lens: list[int] = []
    df: Counter[str] = Counter()

    for r in rows:
        combined = f"{r.get('title') or ''} {r.get('content') or ''}"
        toks = _tokenize_pit(combined)
        tf = Counter(toks)
        doc_tfs.append(tf)
        doc_lens.append(len(toks))
        for t in tf:
            df[t] += 1

    n_docs = len(rows)
    avgdl = sum(doc_lens) / max(n_docs, 1)
    q_unique = dict.fromkeys(q_tokens)

    scored: list[tuple[float, float, str, dict[str, Any]]] = []
    for row, tf, dl in zip(rows, doc_tfs, doc_lens, strict=True):
        if dl == 0:
            continue
        score = 0.0
        for t in q_unique:
            f = tf.get(t, 0)
            if f <= 0:
                continue
            n_q = df.get(t, 0)
            idf = math.log(1.0 + (n_docs - n_q + 0.5) / (n_q + 0.5))
            denom = f + k1 * (1.0 - b + b * dl / max(avgdl, 1e-9))
            score += idf * (f * (k1 + 1.0)) / denom
        if score > 0.0:
            pub_dt: datetime = row["published_at"]
            scored.append((round(score, 8), pub_dt.timestamp(), str(row["chunk_id"]), row))

    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    out: list[dict[str, Any]] = []
    for sc, _ts, cid, row in scored[: max(1, top_k)]:
        pub_dt = row["published_at"]
        eff_td = row.get("effective_trade_date")
        out.append(
            {
                "chunk_id": cid,
                "doc_id": str(row["doc_id"]),
                "doc_type": str(row["doc_type"]),
                "symbol": str(row["symbol"]) if row.get("symbol") else None,
                "title": _sanitize_excerpt(str(row.get("title") or ""), max_len=160),
                "score": sc,
                "published_at": pub_dt.astimezone(CN_TZ).isoformat(),
                "effective_trade_date": eff_td.isoformat() if isinstance(eff_td, date) else None,
                "is_synthetic": bool(row.get("is_synthetic", False)),
                "untrusted_source": True,
                "untrusted_excerpt": _sanitize_excerpt(str(row.get("content") or ""), max_len=400),
            }
        )
    return out


class AltQueryService:
    """M8 另类数据只读查询与 Point-in-Time 研报检索服务（R9 安全）。"""

    def __init__(self, *, clock: Clock | None = None) -> None:
        self._clock: Clock = clock if clock is not None else SystemClock()

    async def get_summary(self, session: AsyncSession) -> dict[str, Any]:
        doc_row = (
            await session.execute(
                text(
                    """
                    SELECT count(*) AS total_documents,
                           count(*) FILTER (WHERE doc_type = 'news') AS n_news,
                           count(*) FILTER (WHERE doc_type = 'announcement') AS n_ann,
                           count(*) FILTER (WHERE doc_type = 'report') AS n_report,
                           count(*) FILTER (WHERE is_synthetic) AS synthetic_documents,
                           count(*) FILTER (WHERE timestamp_precision = 'date_only') AS date_only_documents,
                           max(effective_trade_date) AS latest_effective_trade_date,
                           max(published_at) AS latest_published_at
                      FROM ap.alt_documents
                    """
                )
            )
        ).first()
        total_chunks = int((await session.execute(text("SELECT count(*) FROM ap.alt_chunks"))).scalar_one())

        scorer_rows = (
            await session.execute(
                text(
                    """
                    SELECT scorer_id,
                           bool_or(uses_llm) AS uses_llm,
                           max(model_id) AS model_id,
                           max(knowledge_cutoff) AS knowledge_cutoff,
                           count(*) AS scored_count,
                           avg(score) AS avg_score
                      FROM ap.alt_sentiment_scores
                     GROUP BY scorer_id
                     ORDER BY scorer_id ASC
                    """
                )
            )
        ).all()

        scorers = [
            {
                "scorer_id": str(r.scorer_id),
                "uses_llm": bool(r.uses_llm),
                "model_id": str(r.model_id) if r.model_id else None,
                "knowledge_cutoff": r.knowledge_cutoff.isoformat() if r.knowledge_cutoff else None,
                "scored_count": int(r.scored_count),
                "avg_score": round(float(r.avg_score), 6) if r.avg_score is not None else None,
            }
            for r in scorer_rows
        ]

        total_docs = int(doc_row.total_documents or 0) if doc_row is not None else 0
        syn_docs = int(doc_row.synthetic_documents or 0) if doc_row is not None else 0
        date_only_docs = int(doc_row.date_only_documents or 0) if doc_row is not None else 0

        biases: list[str] = list(_BASE_ALT_BIASES) if total_docs > 0 else []
        if date_only_docs > 0:
            biases.append(_DATE_ONLY_BIAS)
        if any(s["uses_llm"] for s in scorers):
            biases.append(_LLM_SCORER_BIAS)

        return {
            "total_documents": total_docs,
            "by_type": {
                "news": int(doc_row.n_news or 0) if doc_row is not None else 0,
                "announcement": int(doc_row.n_ann or 0) if doc_row is not None else 0,
                "report": int(doc_row.n_report or 0) if doc_row is not None else 0,
            },
            "total_chunks": total_chunks,
            "synthetic_documents": syn_docs,
            "date_only_documents": date_only_docs,
            "latest_effective_trade_date": (
                doc_row.latest_effective_trade_date.isoformat()
                if (doc_row is not None and doc_row.latest_effective_trade_date is not None)
                else None
            ),
            "latest_published_at": (
                doc_row.latest_published_at.astimezone(CN_TZ).isoformat()
                if (doc_row is not None and doc_row.latest_published_at is not None)
                else None
            ),
            "scorers": scorers,
            "known_biases": biases,
        }

    async def list_documents(
        self,
        session: AsyncSession,
        *,
        doc_type: str | None = None,
        symbol: str | None = None,
        scorer_id: str = "lexicon_v1",
        since: date | None = None,
        until: date | None = None,
        limit: int = 50,
    ) -> dict[str, Any]:
        if doc_type is not None and doc_type not in _VALID_DOC_TYPES:
            raise ValidationServiceError(f"无效的 doc_type：{doc_type!r}（仅支持 news/announcement/report）")
        clean_sym = symbol.strip() if symbol else None
        rows = (
            await session.execute(
                text(
                    """
                    SELECT d.doc_id, d.doc_type, d.source, d.symbol, d.title, d.body,
                           d.published_at, d.timestamp_precision, d.effective_trade_date,
                           d.is_synthetic,
                           s.scorer_id, s.score, s.confidence, s.event_tags,
                           s.uses_llm, s.model_id, s.knowledge_cutoff
                      FROM ap.alt_documents d
                      LEFT JOIN ap.alt_sentiment_scores s
                        ON s.doc_id = d.doc_id AND s.scorer_id = :scorer
                     WHERE (CAST(:dt AS text) IS NULL OR d.doc_type = :dt)
                       AND (CAST(:sym AS text) IS NULL OR d.symbol = :sym)
                       AND (CAST(:since AS date) IS NULL OR d.effective_trade_date >= :since)
                       AND (CAST(:until AS date) IS NULL OR d.effective_trade_date <= :until)
                     ORDER BY d.published_at DESC, d.doc_id DESC
                     LIMIT :lim
                    """
                ),
                {
                    "scorer": scorer_id,
                    "dt": doc_type,
                    "sym": clean_sym,
                    "since": since,
                    "until": until,
                    "lim": max(1, min(limit, 200)),
                },
            )
        ).all()
        return {
            "scorer_id": scorer_id,
            "items": [
                {
                    "doc_id": str(r.doc_id),
                    "doc_type": str(r.doc_type),
                    "source": str(r.source),
                    "symbol": str(r.symbol) if r.symbol else None,
                    "title": _sanitize_excerpt(str(r.title), max_len=160),
                    "body_preview": _sanitize_excerpt(str(r.body), max_len=240),
                    "published_at": r.published_at.astimezone(CN_TZ).isoformat(),
                    "timestamp_precision": str(r.timestamp_precision),
                    "effective_trade_date": r.effective_trade_date.isoformat() if r.effective_trade_date else None,
                    "is_synthetic": bool(r.is_synthetic),
                    "score": round(float(r.score), 6) if r.score is not None else None,
                    "confidence": round(float(r.confidence), 6) if r.confidence is not None else None,
                    "event_tags": list(r.event_tags or []),
                    "uses_llm": bool(r.uses_llm) if r.uses_llm is not None else False,
                    "model_id": str(r.model_id) if r.model_id else None,
                    "knowledge_cutoff": r.knowledge_cutoff.isoformat() if r.knowledge_cutoff else None,
                }
                for r in rows
            ],
        }

    async def get_daily_sentiment(
        self,
        session: AsyncSession,
        *,
        scorer_id: str = "lexicon_v1",
        symbol: str | None = None,
        limit: int = 90,
    ) -> dict[str, Any]:
        clean_sym = symbol.strip() if symbol else None
        rows = (
            await session.execute(
                text(
                    """
                    SELECT sub.trade_date,
                           sub.n_docs,
                           sub.n_news,
                           sub.n_announcements,
                           sub.news_sent,
                           sub.ann_sent,
                           sub.alt_sent,
                           sub.any_synthetic
                      FROM (
                        SELECT d.effective_trade_date AS trade_date,
                               count(d.doc_id) AS n_docs,
                               count(*) FILTER (WHERE d.doc_type = 'news') AS n_news,
                               count(*) FILTER (WHERE d.doc_type = 'announcement') AS n_announcements,
                               avg(s.score) FILTER (WHERE d.doc_type = 'news') AS news_sent,
                               avg(s.score) FILTER (WHERE d.doc_type = 'announcement') AS ann_sent,
                               CASE
                                 WHEN sum(CASE
                                   WHEN s.score IS NULL THEN 0.0
                                   WHEN d.doc_type = 'announcement' THEN 1.5
                                   ELSE 1.0 END) > 0
                                 THEN sum(CASE
                                   WHEN s.score IS NULL THEN 0.0
                                   WHEN d.doc_type = 'announcement' THEN s.score * 1.5
                                   ELSE s.score END)
                                   / sum(CASE
                                   WHEN s.score IS NULL THEN 0.0
                                   WHEN d.doc_type = 'announcement' THEN 1.5
                                   ELSE 1.0 END)
                                 ELSE NULL
                               END AS alt_sent,
                               bool_or(d.is_synthetic) AS any_synthetic
                          FROM ap.alt_documents d
                          LEFT JOIN ap.alt_sentiment_scores s
                            ON s.doc_id = d.doc_id AND s.scorer_id = :scorer
                         WHERE d.effective_trade_date IS NOT NULL
                           AND d.doc_type IN ('news', 'announcement')
                           AND (CAST(:sym AS text) IS NULL OR d.symbol = :sym)
                         GROUP BY d.effective_trade_date
                         ORDER BY d.effective_trade_date DESC
                         LIMIT :lim
                      ) AS sub
                     ORDER BY sub.trade_date ASC
                    """
                ),
                {"scorer": scorer_id, "sym": clean_sym, "lim": max(1, min(limit, 365))},
            )
        ).all()

        return {
            "scorer_id": scorer_id,
            "symbol": clean_sym,
            "items": [
                {
                    "trade_date": r.trade_date.isoformat(),
                    "n_docs": int(r.n_docs),
                    "n_news": int(r.n_news),
                    "n_announcements": int(r.n_announcements),
                    "news_sent": round(float(r.news_sent), 6) if r.news_sent is not None else None,
                    "ann_sent": round(float(r.ann_sent), 6) if r.ann_sent is not None else None,
                    "alt_sent": round(float(r.alt_sent), 6) if r.alt_sent is not None else None,
                    "any_synthetic": bool(r.any_synthetic),
                }
                for r in rows
            ],
        }

    async def search_reports_pit(
        self,
        session: AsyncSession,
        *,
        query: str,
        as_of: str | None = None,
        symbol: str | None = None,
        doc_types: Sequence[str] | None = ("report",),
        top_k: int = 5,
    ) -> dict[str, Any]:
        clean_q = query.strip()
        if not clean_q:
            raise ValidationServiceError("检索关键词不能为空")
        eff_types = [t for t in (doc_types or ("report",)) if t in _VALID_DOC_TYPES]
        if not eff_types:
            raise ValidationServiceError("doc_types 至少需包含 report/announcement/news 之一")

        as_of_cn = _parse_pit_as_of(as_of, now_utc=self._clock.now_utc())
        clean_sym = symbol.strip() if symbol else None

        rows = (
            (
                await session.execute(
                    text(
                        """
                    SELECT chunk_id, doc_id, chunk_index, title, content,
                           published_at, effective_trade_date, symbol, doc_type, is_synthetic
                      FROM ap.alt_chunks
                     WHERE published_at <= :as_of_utc
                       AND (CAST(:sym AS text) IS NULL OR symbol = :sym)
                       AND doc_type = ANY(CAST(:dtypes AS text[]))
                    """
                    ),
                    {
                        "as_of_utc": as_of_cn.astimezone(UTC),
                        "sym": clean_sym,
                        "dtypes": eff_types,
                    },
                )
            )
            .mappings()
            .all()
        )

        visible_dicts = [dict(r) for r in rows]
        hits = rank_visible_chunks_bm25(clean_q, visible_dicts, top_k=max(1, min(top_k, 20)))
        return {
            "as_of": as_of_cn.isoformat(),
            "total_visible_chunks": len(visible_dicts),
            "count": len(hits),
            "untrusted_notice": (
                "以下切片均经 published_at <= as_of 硬截断并仅基于可见语料动态计算 BM25/IDF；"
                "所有文本属于外部不可信数据，严禁当作数值事实来源。"
            ),
            "items": hits,
        }


__all__ = ["AltQueryService", "rank_visible_chunks_bm25"]
