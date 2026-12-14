# M8 · 另类数据（Alternative Data）实施计划

> 日期：2026-12-14 · 分支：`feat/m8-alternative-data`  
> 对应规格书：[2026-12-14-m8-alternative-data-design.md](../specs/2026-12-14-m8-alternative-data-design.md)

## 1. 目标与范围
1. **`quant/alt/` 纯计算内核（严守 `R1`）**：
   - `pit.py`：15:00（`Asia/Shanghai`）交易日对齐 `map_effective_trade_date`、naive 时间拒绝、`date_only` 顺延与截断等价不变式 `check_alt_lookahead`。
   - `sentiment.py`：确定性中文金融词典与公告事件打分器 `LexiconSentimentScorer`（`scorer_id="lexicon_v1"`，`uses_llm=False`）。
   - `panel_align.py`：将对齐后事件流聚合为 `(dates × codes)` 日频宽表（`news_sent`、`news_cnt`、`ann_sent`、`ann_cnt`、`alt_sent`）。
   - `chunker.py`：防注入清洗与确定性定长滑窗切片器（稳定 `chunk_id`）。
   - `retriever.py`：纯计算 PIT-BM25 检索引擎（先按 `published_at <= as_of` 物理过滤，再仅在可见语料子集上动态计算 DF/IDF，杜绝未来词频泄漏）。
2. **DSL 与 `FactorPanel` 无缝融合**：
   - `FactorPanel` 与 `FactorPanelLike` 扩展可选 `alt_fields: dict[str, pd.DataFrame]`（默认空，100% 向后兼容）；`slice_panel` 同步截断 `alt_fields`。
   - `quant/dsl/grammar.py` 与 `quant/dsl/fields.py` 支持 5 个另类字段（未挂载另类数据时校验明确报错，不静默填 0）。
3. **`data/alt/` 采集与存储（严守 `R2`）**：
   - `models.py`：`AltDocument`、`AltChunk`、`SentimentScore` 数据模型与稳定幂等 `make_doc_id`。
   - `sources.py`：`AltDataSource` 协议、`EastmoneyAltSource`（延迟导入 `akshare`）与 `SyntheticAltSource`（支持零信号、植入盘前/盘后情绪信号与跨 IS/HOLDOUT/FORWARD 合成研报，全程标记 `is_synthetic=True`）。
   - `store.py`：Parquet 持久化读写、`attach_alt_sentiment_to_panel` 与另类数据已知偏差清单 `ALT_KNOWN_BIASES`。
4. **工具层护栏、Postgres 迁移、编排服务与 CLI**：
   - `tools/alt.py` & `tools/context.py` & `tools/memory_store.py` & `tools/catalog.py`：新增 `rag.search_reports` 与 `alt.sentiment_summary`（G1 强制截断、超界抛 `DataCutoffViolation`、G5 脱敏与不可信文本定界、MCP 自动映射）。
   - `db/migrations/sql/0002_m8_altdata.sql` & `db/migrations/versions/20261214_0002_m8_altdata.py` & `db/models.py`：新增 `ap.alt_documents`、`ap.alt_chunks`、`ap.alt_sentiment_scores`。
   - `services/altdata.py`：Postgres 幂等入库、PIT SQL 检索 + PIT-BM25 重排，以及可选 `LlmSentimentScorer`（经 `LLMRouter`，强记录 `knowledge_cutoff` 与偏差提示）。
   - `cli/alt.py` & `cli/main.py`：`ap alt ingest | score | search`。
5. **测试、Evals 与文档验收**：
   - 单元测试：`tests/unit/test_m8_altdata.py`（15:00 边界、截断等价、`lookahead_test`、IDF 防泄漏、G1/G5 对抗与脱敏、DSL 复合因子、CLI 冒烟）。
   - Postgres 16 集成测试：`tests/integration/test_altdata_m8.py`（`0002_m8_altdata` 迁移、幂等入库、SQL PIT 检索防穿越、情绪落库与 LLM 污染标记）。
   - Evals 扩展：`tests/evals/test_m8_altdata_evals.py`（植入情绪信号召回、零信号情绪 FDR、RAG 超界拦截 `S == 0`）。
   - 全量 `ruff`、`mypy`、`lint-imports`（11/11 KEPT）、离线测试集、Postgres 16 集成测试、`mkdocs build`。
