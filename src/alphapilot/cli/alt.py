"""M8 另类数据命令行：`ap alt ingest | score | search`。"""

from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Annotated, Literal

import pandas as pd
import typer

from alphapilot.data.alt.sources import EastmoneyAltSource, SyntheticAltSource
from alphapilot.data.alt.store import (
    build_pit_retriever,
    load_alt_documents_parquet,
    save_alt_documents_parquet,
    save_sentiment_parquet,
    score_documents_lexicon,
)
from alphapilot.quant.alt.pit import cutoff_datetime_for_trade_date, normalize_published_at

alt_app = typer.Typer(help="M8 另类数据：新闻/公告情绪采集打分与 Point-in-Time 研报检索。", no_args_is_help=True)


def _business_calendar(start: date, end: date) -> list[date]:
    return [ts.date() for ts in pd.bdate_range(start, end)]


@alt_app.command("ingest")
def cmd_alt_ingest(
    ctx: typer.Context,
    source: Annotated[Literal["synthetic", "eastmoney"], typer.Option("--source", help="数据源")] = "synthetic",
    start: Annotated[str, typer.Option("--start", help="起始日期 YYYY-MM-DD")] = "2024-01-02",
    end: Annotated[str, typer.Option("--end", help="截止日期 YYYY-MM-DD")] = "2024-03-29",
    symbols: Annotated[str, typer.Option("--symbols", help="逗号分隔的 6 位股票代码")] = "000001,600519,000858,601318",
    out: Annotated[Path, typer.Option("--out", help="输出 Parquet 路径")] = Path("outputs/alt/documents.parquet"),
    seed: Annotated[int, typer.Option("--seed", help="合成模式随机种子")] = 20261214,
) -> None:
    """采集新闻、公告与研报并按 15:00 PIT 规则对齐后落盘。"""
    s_date = date.fromisoformat(start)
    e_date = date.fromisoformat(end)
    sym_list = [s.strip() for s in symbols.split(",") if s.strip()]
    cal = _business_calendar(s_date, e_date)

    if source == "synthetic":
        docs = SyntheticAltSource(seed=seed, mode="null").fetch_documents(
            symbols=sym_list,
            start=s_date,
            end=e_date,
            calendar=cal,
        )
    else:
        docs = EastmoneyAltSource().fetch_documents(
            symbols=sym_list,
            start=s_date,
            end=e_date,
            calendar=cal,
        )

    save_alt_documents_parquet(docs, out)
    payload = {
        "source": source,
        "count": len(docs),
        "is_synthetic": any(d.is_synthetic for d in docs),
        "out": str(out),
    }
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"已采集 {len(docs)} 篇另类文档（source={source}, is_synthetic={payload['is_synthetic']}）→ {out}")


@alt_app.command("score")
def cmd_alt_score(
    ctx: typer.Context,
    in_path: Annotated[Path, typer.Option("--in", help="输入文档 Parquet")] = Path("outputs/alt/documents.parquet"),
    out: Annotated[Path, typer.Option("--out", help="输出情绪分 Parquet")] = Path("outputs/alt/scores.parquet"),
) -> None:
    """使用确定性金融词典（lexicon_v1，零 LLM、零污染）批量打分并落盘。"""
    docs = load_alt_documents_parquet(in_path)
    scores = score_documents_lexicon(docs)
    save_sentiment_parquet(scores, out)
    avg_score = round(sum(s.score for s in scores) / len(scores), 4) if scores else 0.0
    payload = {
        "scorer_id": "lexicon_v1",
        "uses_llm": False,
        "count": len(scores),
        "mean_score": avg_score,
        "out": str(out),
    }
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"已完成 {len(scores)} 篇文档词典打分（mean={avg_score:+.4f}）→ {out}")


@alt_app.command("search")
def cmd_alt_search(
    ctx: typer.Context,
    query: Annotated[str, typer.Argument(help="检索查询词")],
    as_of: Annotated[str, typer.Option("--as-of", help="Point-in-Time 截止时间（YYYY-MM-DD 或带时区 ISO）")],
    in_path: Annotated[Path, typer.Option("--in", help="文档 Parquet 路径")] = Path("outputs/alt/documents.parquet"),
    symbol: Annotated[str | None, typer.Option("--symbol", help="可选个股过滤")] = None,
    doc_type: Annotated[
        str | None,
        typer.Option("--doc-type", help="可选文档类别：report/news/announcement"),
    ] = "report",
    top_k: Annotated[int, typer.Option("--top-k", help="返回条数")] = 5,
) -> None:
    """按 Point-in-Time 时间点检索研报/公告切片（严禁返回晚于 as_of 的文档）。"""
    docs = load_alt_documents_parquet(in_path)
    if len(as_of.strip()) == 10:
        as_of_dt = cutoff_datetime_for_trade_date(date.fromisoformat(as_of.strip()))
    else:
        as_of_dt = normalize_published_at(datetime.fromisoformat(as_of.strip()), precision="exact")

    retriever = build_pit_retriever(docs)
    doc_types = (doc_type,) if doc_type else None
    hits = retriever.search(query, as_of=as_of_dt, symbol=symbol, doc_types=doc_types, top_k=top_k)
    payload = {
        "query": query,
        "as_of": as_of_dt.isoformat(),
        "count": len(hits),
        "hits": [
            {
                "doc_id": h.doc_id,
                "chunk_id": h.chunk_id,
                "score": h.score,
                "published_at": h.published_at.isoformat(),
                "effective_trade_date": h.effective_trade_date.isoformat() if h.effective_trade_date else None,
                "symbol": h.symbol,
                "is_synthetic": h.is_synthetic,
                "content": h.content,
            }
            for h in hits
        ],
    }
    if ctx.obj and ctx.obj.get("json"):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"PIT 检索（as_of={as_of_dt.isoformat()}）命中 {len(hits)} 条：")
        for i, h in enumerate(hits, 1):
            print(f"  {i}. [{h.doc_id}] score={h.score:.4f} pub={h.published_at.isoformat()} sym={h.symbol}")
            print(f"     {h.content[:120]}")
