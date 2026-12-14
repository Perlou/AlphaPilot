"""研报与新闻文本防注入净化及确定性滑窗切片（纯计算，严守 R1）。"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MD_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_MULTI_WS_RE = re.compile(r"[ \t]+")


def sanitize_alt_text(text: str, *, max_len: int | None = None) -> str:
    """入库与切片前的确定性文本净化：去控制字符、折叠 HTML 与 Markdown 链接。"""
    cleaned = _CONTROL_CHAR_RE.sub("", text)
    cleaned = _MD_LINK_RE.sub(r"\1", cleaned)
    cleaned = _HTML_TAG_RE.sub("", cleaned)
    cleaned = _MULTI_WS_RE.sub(" ", cleaned).strip()
    if max_len is not None and len(cleaned) > max_len:
        return cleaned[:max_len]
    return cleaned


@dataclass(frozen=True)
class TextChunk:
    """带 Point-in-Time 时间戳的不可变文档切片。"""

    chunk_id: str
    doc_id: str
    chunk_index: int
    content: str
    published_at: datetime
    effective_trade_date: date | None
    symbol: str | None
    doc_type: str
    is_synthetic: bool = False
    title: str = ""


def chunk_document(
    *,
    doc_id: str,
    title: str,
    body: str,
    published_at: datetime,
    effective_trade_date: date | None,
    symbol: str | None,
    doc_type: str,
    is_synthetic: bool = False,
    chunk_size: int = 400,
    overlap: int = 60,
) -> list[TextChunk]:
    """将单篇文档确定性地切分为带时间元数据的切片列表。"""
    if chunk_size <= 0:
        raise ValueError("chunk_size 必须 > 0")
    if overlap < 0 or overlap >= chunk_size:
        raise ValueError("overlap 必须满足 0 <= overlap < chunk_size")
    if published_at.tzinfo is None or published_at.utcoffset() is None:
        raise ValueError("published_at 必须带时区信息")

    clean_title = sanitize_alt_text(title)
    clean_body = sanitize_alt_text(body)
    full = f"{clean_title}\n{clean_body}".strip() if clean_title else clean_body
    if not full:
        return []

    chunks: list[TextChunk] = []
    step = chunk_size - overlap
    start = 0
    idx = 0
    n = len(full)
    while start < n:
        end = min(n, start + chunk_size)
        if end < n:
            # 尽量在中文句号/换行/分号边界处自然断开
            split_at = -1
            for sep in ("。", "\n", "；", ".", ";"):
                pos = full.rfind(sep, start + step // 2, end)
                split_at = max(split_at, pos)
            if split_at != -1:
                end = split_at + 1
        piece = full[start:end].strip()
        if piece:
            chunks.append(
                TextChunk(
                    chunk_id=f"{doc_id}:c{idx:03d}",
                    doc_id=doc_id,
                    chunk_index=idx,
                    content=piece,
                    published_at=published_at,
                    effective_trade_date=effective_trade_date,
                    symbol=symbol,
                    doc_type=doc_type,
                    is_synthetic=is_synthetic,
                    title=clean_title,
                )
            )
            idx += 1
        if end >= n:
            break
        next_start = max(start + 1, end - overlap)
        start = next_start
    return chunks
