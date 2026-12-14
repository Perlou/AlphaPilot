"""另类数据采集与本地 Parquet 存储包（严守 R2：不碰数据库与 LLM）。"""

from alphapilot.data.alt.models import (
    ALT_KNOWN_BIASES,
    ALT_LLM_SCORER_BIAS,
    AltDocType,
    AltDocument,
    SentimentRecord,
    make_doc_id,
)
from alphapilot.data.alt.sources import AltDataSource, EastmoneyAltSource, SyntheticAltSource
from alphapilot.data.alt.store import (
    attach_alt_sentiment_to_panel,
    build_alt_chunks,
    build_pit_retriever,
    load_alt_documents_parquet,
    load_sentiment_parquet,
    save_alt_documents_parquet,
    save_sentiment_parquet,
    score_documents_lexicon,
)

__all__ = [
    "ALT_KNOWN_BIASES",
    "ALT_LLM_SCORER_BIAS",
    "AltDataSource",
    "AltDocType",
    "AltDocument",
    "EastmoneyAltSource",
    "SentimentRecord",
    "SyntheticAltSource",
    "attach_alt_sentiment_to_panel",
    "build_alt_chunks",
    "build_pit_retriever",
    "load_alt_documents_parquet",
    "load_sentiment_parquet",
    "make_doc_id",
    "save_alt_documents_parquet",
    "save_sentiment_parquet",
    "score_documents_lexicon",
]
