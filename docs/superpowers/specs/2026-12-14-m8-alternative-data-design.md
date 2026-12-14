# AlphaPilot M8 另类数据设计规格书（Alternative Data Design Spec）

> 状态：**已批准并完成实施** · 版本 v1.0 · 日期 2026-12-14  
> 上级权威规格书：[2026-11-08-alphapilot-design.md](2026-11-08-alphapilot-design.md)（v1.3.2）  
> 约束基准：[诚实性宪章](../../honesty-charter.md) · [ADR-0001..0008](../../adr/README.md) · 架构依赖契约 `L0` & `R1`–`R10`

---

## 0. 一句话

**在严格不削弱 AlphaPilot 诚实性宪章与既有分层架构的前提下，为研究与生产链路补齐「15:00 Point-in-Time 对齐的新闻/公告情绪因子」与「时间点可证、抗注入、可脱敏的研报 Point-in-Time RAG」。**

---

## 1. 背景、目标与非目标

### 1.1 背景
M0–M7 已构建完整的量价+财报因子研究、审批、模拟盘对账、Monitor Graph 与 Evals 评测体系。A 股市场存在显著的文本信息溢价与事件驱动效应（公告、新闻、卖方研报），但另类数据极易引入四类隐蔽作弊：
1. **盘后时间泄漏**：15:00 收盘后发布的公告/新闻被归入当日交易日，导致当日因子“预见”盘后利好/利空；
2. **事后 LLM 标注污染**：用具备未来知识的 LLM 回溯给历史新闻打分，把未来事件结果隐含写进历史情绪分数；
3. **RAG 穿越与年代反推**：研报检索未严格按 `as_of` 物理过滤，或把研报中的日期/个股代码直接送进 Research Agent 上下文，破坏样本隔离；
4. **Prompt Injection**：外部新闻、公告或研报正文中包含恶意指令文本，诱导 Agent 偏离任务或伪造结论。

### 1.2 目标
| # | 目标 | 验收标准 |
|---|---|---|
| M8-G1 | **15:00 Point-in-Time 情绪因子管线** | 任何 `published_at > T 15:00:00 (Asia/Shanghai)` 或非交易日发布的事件一律映射至下一交易日；通过 `lookahead_test` 与截断等价单测 |
| M8-G2 | **双轨可插拔情绪打分** | 默认提供零 LLM、零网络、100% 确定性的金融词典打分器（满足 `R1/R2/R7`、`contamination=none`）；可选提供经 `LLMRouter` 的离线批量打分服务，强制记录 `knowledge_cutoff` 与偏差披露 |
| M8-G3 | **研报 Point-in-Time RAG** | 严格遵循 ADR-0001（只用 Postgres + 离线本地检索，不引入外部向量数据库）；物理过滤 `published_at <= as_of`；接入 `ToolGateway`（受 G1/G5/G6 护栏与防注入净化保护）与 MCP Server |
| M8-G4 | **无缝融入 DSL、流水线与 Evals** | 日频聚合情绪宽表可作为可选字段接入 `FactorPanel` 与 DSL；新增 M8 专项测试与 Evals 用例（PIT 边界测试、RAG 穿越拦截 `S == 0`、情绪植入召回与零信号 FDR） |

### 1.3 非目标（Non-goals）
- **不做**盘中/分钟级实时新闻流推送与高频事件交易（仍保持日频收盘流水线 + `T+1` 执行模型）。
- **不做**引入外部向量数据库（Milvus / Qdrant / Chroma / Weaviate）或 LangChain RAG 组件（严格遵守 ADR-0001 与 ADR-0005）。
- **不做**在每日交易流水线（`pipeline/`）或量化内核（`quant/`）中实时调用 LLM 进行情绪打分（严格遵守 `R1`、`R2`、`R7`）。
- **不做**绕过 `TrialLedger` 的“纯文本研报选股推荐”——研报 RAG 仅用于辅助研究提出假设或辅助 Monitor 诊断解释，任何进入策略的信号必须化为可复现的因子并通过完整 IS/HOLDOUT 检验与人工审批。

---

## 2. 核心规则：Point-in-Time 时间对齐铁律

### 2.1 有效交易日映射函数 `map_effective_trade_date`
统一时区为 `Asia/Shanghai`（`UTC+8`），给定有序交易日历 `calendar: Sequence[date]`（升序）与文档发布时间戳 `published_at: datetime`：

1. **强制带时区**：若 `published_at.tzinfo is None`，直接抛出 `ValueError`（禁止隐式本地时间猜测）。
2. **粗粒度日期保守处理**：若原始数据源仅提供日期（无时分秒，如 `2025-03-10`），解析层必须显式标注 `timestamp_precision = "date_only"`，并保守归一化为当日 `15:00:01+08:00`（强制推迟到下一交易日，宁可滞后一日，绝不产生盘中前视）。
3. **15:00 截止规则**：
   - 将 `published_at` 转换为 `Asia/Shanghai`，记日期为 $d$、时刻为 $t$；
   - 若 $d \in \text{calendar}$ **且** $t \le \text{15:00:00}$：$\text{effective\_trade\_date} = d$（代表该信息在交易日 $d$ 收盘前已公开，可用于 $d$ 收盘后的信号计算并在 $d+1$ 交易）；
   - 否则（$d \notin \text{calendar}$，或 $t > \text{15:00:00}$）：$\text{effective\_trade\_date} = \min\{c \in \text{calendar} \mid c > d\}$（下一个交易日）；
   - 若不存在晚于 $d$ 的交易日（落在日历末尾之后）：返回 `None`（当前面板不纳入，等待日历扩展）。

### 2.2 截断等价不变式（Lookahead Invariant）
对任意截断交易日 $T_{\text{cut}}$：
- 令 $E_{\le}$ 为仅保留 `published_at <= T_cut 15:00:00+08:00` 的事件子集；
- 对全量事件 $E$ 计算得到的情绪面板 $P(E)$，与仅用 $E_{\le}$ 计算得到的情绪面板 $P(E_{\le})$，在所有日期 $d \le T_{\text{cut}}$ 上必须**逐元素完全一致**（包括 `NaN` 掩码）。
- 同样规则适用于研报 RAG：给定 `as_of = T_cut 15:00:00+08:00`，向索引库追加任意 `published_at > as_of` 的未来研报，同一查询的 `top_k` 文档 ID、切片顺序与相关性得分必须**完全不变**（含 IDF/BM25 语料统计也必须只基于 `published_at <= as_of` 的文档子集计算，防止未来词频泄漏！）。

> **关键细节（防止 IDF 未来泄漏）**：传统静态全局 IDF 会把未来年份的新热词频率混入历史检索权重。M8 的 Point-in-Time 检索器在按 `published_at <= as_of` 过滤出可见语料切片后，**仅基于可见切片子集动态计算 BM25 / TF-IDF 权重**，从数学上杜绝语料级前视。

---

## 3. 新闻与公告情绪子系统

### 3.1 统一事件数据模型（`AltDocument`）
所有新闻、公告、研报在采集层归一化为统一不可变记录：

| 字段 | 类型 | 说明 |
|---|---|---|
| `doc_id` | `str` | 稳定幂等主键：`sha256(source + doc_type + symbol + published_at_iso + title)[:24]`（带前缀 `altdoc_`） |
| `doc_type` | `Literal["news", "announcement", "report"]` | 文档类别 |
| `source` | `str` | 来源标识，如 `eastmoney_news` / `eastmoney_ann` / `eastmoney_report` / `synthetic` |
| `symbol` | `str \| None` | 6 位 A 股代码（如 `600519`）；宏观/行业研报可为 `None` |
| `title` | `str` | 经 `sanitize_text` 净化的标题 |
| `body` | `str` | 经 `sanitize_text` 净化的正文摘要或全文 |
| `published_at` | `datetime` | 带时区的发布时间（统一存 UTC，计算对齐转 `Asia/Shanghai`） |
| `timestamp_precision` | `Literal["exact", "date_only"]` | 时间戳精度标记 |
| `effective_trade_date` | `date \| None` | 按 §2.1 计算的有效交易日 |
| `is_synthetic` | `bool` | 是否为合成语料（严格传递至快照、trial 与报告，严守原则六） |
| `metadata` | `dict[str, Any]` | 来源扩展字段（如券商机构名、公告分类、评级标签，严禁含未来字段） |

### 3.2 双轨情绪打分架构
1. **轨 A：确定性金融词典打分器（默认，`quant/alt/sentiment.py`，纯计算，严守 `R1`）**
   - `scorer_id = "lexicon_v1"`，`uses_llm = False`，`knowledge_cutoff = None`（零污染）。
   - 机制：
     - 内置中文 A 股金融情感词典（正向词、负向词、公告事件强信号词如「业绩预增/回购/增持/分红/中标」vs「业绩预亏/减持/立案调查/行政处罚/商誉减值/ST 风险」）；
     - 支持否定词翻转（如「不构成」「未发生」「同比下降」）与程度副词权重（如「大幅」「显著」「略微」）；
     - 标题权重高于正文（如 `0.65 * title_score + 0.35 * body_score`），输出标准化分数 `score ∈ [-1.0, 1.0]` 与 `confidence ∈ [0.0, 1.0]`、`event_tags: tuple[str, ...]`。
   - 100% 离线、确定性、可在 `quant/` 与 `pipeline/` 中直接运行，零 API 成本。
2. **轨 B：可选离线 LLM 批量打分器（`services/altdata.py`，走 `LLMRouter`，严守 `L0` & `R7`）**
   - `scorer_id = "llm:<model_id>:<prompt_hash>"`，`uses_llm = True`，自动继承所用模型的 `knowledge_cutoff`。
   - **只允许离线批处理写入特征表**（`ap alt score --scorer llm`），绝不在 `pipeline/` 日频交易执行中同步调用。
   - **诚实性联动**：当 `FactorPanel` 挂载了 `uses_llm = True` 的情绪特征时：
     - 必须在快照 `known_biases` 自动追加「历史情绪由事后 LLM 标注，存在模型知识截止日前的潜在语义/事件污染」；
     - 在 Research 评估与报告中，必须将该打分模型的 `knowledge_cutoff` 纳入 `contamination` 最晚截止日计算（原则四）。

### 3.3 日频宽表聚合与 DSL 集成（`quant/alt/panel_align.py`）
将按 `effective_trade_date` 对齐后的事件流聚合为 `(dates × codes)` 宽表，产出以下标准可选另类字段（默认窗口内无事件时：计数为 `0.0`，情绪均值为 `NaN`，支持显式衰减滚动）：

| DSL 字段名 | 定义 | 说明 |
|---|---|---|
| `news_sent` | 当日有效新闻情绪加权均值 `[-1, 1]` | 无新闻日为 `NaN` |
| `news_cnt` | 当日有效新闻篇数（`log1p(count)` 或原始计数的标准化版本，定为原始计数 `>= 0.0`） | 无新闻日为 `0.0` |
| `ann_sent` | 当日有效公告情绪加权均值 `[-1, 1]` | 反映业绩/回购/减持等硬事件 |
| `ann_cnt` | 当日有效公告篇数（`>= 0.0`） | 无公告日为 `0.0` |
| `alt_sent` | 合并新闻+公告的当日情绪均值（事件加权，公告权重 1.5x） | 方便单字段编写复合因子 |

- **DSL 扩展**：
  - `FactorPanel` 新增可选属性 `alt_fields: dict[str, pd.DataFrame] = field(default_factory=dict)`，向后 100% 兼容（默认为空，零影响 M1–M7 全部测试与 golden 对拍）。
  - `quant/dsl/fields.py` 的 `daily_fields(panel)` 自动合入 `panel.alt_fields` 中声明的合法另类字段；DSL 语法白名单扩展上述 5 个字段名（`news_sent`, `news_cnt`, `ann_sent`, `ann_cnt`, `alt_sent`），研究员可直接使用如 `ts_mean(alt_sent, 5)`、`cs_rank(ts_sum(ann_sent, 20)) - cs_rank(ts_std(ret, 20))` 等表达式。
  - 若当前面板未加载另类数据却在 DSL 中引用了上述字段，校验阶段直接返回清晰错误（`AltDataUnavailable`），不静默填充 0。

---

## 4. 研报 Point-in-Time RAG 子系统

### 4.1 文档切分与索引策略
1. **确定性切片（`quant/alt/chunker.py`）**：
   - 研报正文先经 `sanitize_text` 清洗（去控制字符、折叠 HTML/Markdown 链接，防 Prompt Injection）；
   - 按段落/句号边界做定长滑动切分（默认 `chunk_size = 400` 字符，`overlap = 60` 字符），每片生成稳定 `chunk_id = f"{doc_id}:c{idx:03d}"`；
   - 每条切片**冗余存储** `published_at`、`effective_trade_date`、`symbol`、`doc_type`、`is_synthetic`，确保任何查询在单表/单索引层面即可做时间物理截断。
2. **双模式检索引擎（严守 ADR-0001，不引入外部向量库）**：
   - **纯计算离线引擎（`quant/alt/retriever.py`）**：
     - 中文分词/字符 n-gram（2-gram + 3-gram + 英文/数字 token，零外部重型分词依赖、支持纯中文金融术语如「低波动」「业绩预增」「自由现金流」）；
     - **PIT-BM25 + 可选局部余弦混合打分**：先按 `published_at <= as_of`（及可选 `symbol` / `doc_type`）过滤出可见切片集 $C_{\le}$，再**仅在 $C_{\le}$ 上计算文档频次 DF 与 BM25 分数**，完全杜绝未来词频泄漏；
     - 确定性排序：按 `(-score, -published_at_ts, chunk_id)` 决胜，保证回放 100% 逐字节一致。
   - **Postgres 16 生产存储与查询（`db/models.py` + `services/altdata.py`）**：
     - 通过 Alembic 迁移 `0002_m8_altdata.py` 新增三张表（位于 `ap` schema）：
       1. `ap.alt_documents`（主键 `doc_id`，索引 `(doc_type, effective_trade_date)`, `(symbol, published_at)`，含 `is_synthetic`、`timestamp_precision`、只追加/幂等 `ON CONFLICT DO NOTHING`）；
       2. `ap.alt_chunks`（主键 `chunk_id`，外键 `doc_id`，冗余 `published_at`、`effective_trade_date`、`symbol`、`content`、`tsv` 生成列或应用层同步 `tsvector`）；
       3. `ap.alt_sentiment_scores`（复合主键 `(doc_id, scorer_id)`，记录 `score`、`confidence`、`event_tags`、`uses_llm`、`model_id`、`knowledge_cutoff`、`scored_at`）。
     - 生产查询先在 SQL 层用 `WHERE published_at <= :as_of` 强截断（必要时加 `effective_trade_date <= :as_of_trade_date`），再在候选集上执行 PIT-BM25 重排，无需强依赖 `pgvector` 扩展即可在现有 Postgres 16 镜像开箱运行。

### 4.2 护栏、脱敏与防注入（对接 `tools/` 与 MCP）
新增两个只读工具（挂载在 `tools/alt.py`，按 profile 注册并暴露给 MCP）：

| 工具名（内部 / MCP） | 允许 Profile | 护栏约束 | 计入 Trial? |
|---|---|---|---|
| `rag.search_reports` / `rag_search_reports` | `research`, `ops` | **G1 强时间截断** + **G5 脱敏** + **G6 限流** + **不可信文本定界** | 否（背景检索不构成统计检验；由此生成的因子在 `factor.evaluate` 时正常计入全局 N） |
| `alt.sentiment_summary` / `alt_sentiment_summary` | `research`, `ops` | **G1 区间限制**（`research` 仅允许 IS 区间聚合覆盖率与分布）+ **G5 脱敏** + **G6 限流** | 否（仅返回字段可用性/覆盖率/起止前后的脱敏摘要，不返回 IC/收益） |

**G1（Point-in-Time 强制截断）**：
- `research` profile：
  - 若调用方未传 `as_of`，`ToolGateway` 自动注入 `as_of = ctx.split.is_end 15:00:00+08:00`；
  - 若调用方显式传入的 `as_of > ctx.split.is_end 15:00:00+08:00`，**直接拒绝并抛出 `DataCutoffError`（`GuardrailError` 子类）**，不静默截断（与现有 G1 语义一致！）。
- `ops` profile：
  - 允许查询截至运维目标交易日收盘/盘后的文档（`as_of <= trade_date 23:59:59+08:00`），且不可越过 `ctx.clock.now()`（防模拟回放穿越未来）。

**G5（脱敏与防注入）**：
- `research` profile 下，`rag.search_reports` 返回的每个 `excerpt` 经过 `_redact_string` 自动抹除所有日期（`[date]`）与股票代码（`[code]`），且**不返回**原始 `published_at` 具体日期和 `symbol` 字段（仅返回 `doc_id`、`chunk_id`、`score`、`relative_bucket` 如 `"recent_is"` / `"earlier_is"` 与 `untrusted_excerpt`），彻底堵死 planner 通过研报猜出年份或个股的通道！
- `ops` profile 下，允许保留 `published_at` 与 `symbol` 供 Monitor Agent 做单日异动溯源，但同样强制标记 `untrusted_source: true` 且禁止作为任何数值事实来源（`faithfulness` 仍只认数据库数值字段，绝不把研报正文里的目标价/盈利预测当作事实数字）。

---

## 5. 数据源、数据湖与快照集成

### 5.1 另类数据源（`data/alt/`，严守 `R2`）
- `AltDataSource` 协议：`fetch_news(...)`、`fetch_announcements(...)`、`fetch_reports(...)`。
- `EastmoneyAltSource`（`data/alt/eastmoney.py`）：延迟导入 `akshare`，拉取东财个股新闻、公告与研报摘要，缺失具体时刻的条目严格标记 `timestamp_precision = "date_only"`。
- `SyntheticAltSource`（`data/alt/synthetic.py`）：确定性合成语料生成器（`np.random.default_rng(seed)`），支持：
  - **纯噪声模式（零信号）**：用于验证另类情绪因子在零信号面板上的 FDR 达标；
  - **植入情绪信号模式**：在指定股票和交易日之前（`<= 14:30`）植入与未来超额收益相关的正/负面公告与新闻，并在盘后（`>= 15:30`）植入干扰事件用于测试 15:00 对齐边界；
  - **研报测试语料**：生成跨 IS / HOLDOUT / FORWARD 三个时间段的合成研报（含特征关键词与“未来金丝雀词 canary token”），用于自动化验证 PIT RAG 绝不召回 `> as_of` 的文档。
  - 所有合成文档强制 `is_synthetic = True`。

### 5.2 数据湖与偏差披露（严守原则六 & 原则七）
- Lake 新增路径分区：`alt/documents/year=YYYY/part.parquet` 与 `alt/sentiment/scorer=<id>/year=YYYY/part.parquet`（内容寻址与快照清单哈希校验复用既有 `Lake` 与 `SnapshotManifest` 机制）。
- 若面板合并了另类数据，自动在 `known_biases` 中追加另类数据已知偏差清单：
  1. 新闻/研报覆盖度偏向大市值与热门股（覆盖偏差）；
  2. 卖方研报存在显著乐观倾斜（乐观偏差）；
  3. 仅含日期无时刻的公告/研报已保守延后至下一交易日（时滞偏差）；
  4. 若使用 LLM 历史打分，强制标注模型 `knowledge_cutoff` 污染风险。

---

## 6. 架构分层与模块布局（严守 `L0` & `R1`–`R10`）

```text
src/alphapilot/
├── quant/alt/                      # R1 纯计算内核（零 IO、零 DB、零 LLM）
│   ├── __init__.py
│   ├── pit.py                      # 15:00 交易日对齐 map_effective_trade_date + 截断等价校验
│   ├── sentiment.py                # 确定性金融词典打分器 LexiconSentimentScorer
│   ├── panel_align.py              # 事件流 → (dates×codes) 宽表聚合（news_sent/ann_sent 等）
│   ├── chunker.py                  # 确定性文档切片器（防注入清洗 + 稳定 chunk_id）
│   └── retriever.py                # 纯计算 PIT-BM25 检索引擎（动态可见语料 IDF）
├── data/alt/                       # R2 另类数据采集与 Parquet 存储（不碰 DB 与 LLM）
│   ├── __init__.py
│   ├── models.py                   # AltDocument / AltChunk / SentimentScore 数据类
│   ├── sources.py                  # AltDataSource 协议 + EastmoneyAltSource + SyntheticAltSource
│   └── store.py                    # Lake 另类 Parquet 读写与 FactorPanel 挂载辅助
├── tools/alt.py                    # R4 护栏封装：rag.search_reports / alt.sentiment_summary
├── db/migrations/versions/
│   └── 0002_m8_altdata.py          # R8 Alembic 迁移：ap.alt_documents / alt_chunks / alt_sentiment_scores
├── services/altdata.py             # L0 编排层：入库、可选 LLM 离线批打分、Postgres PIT RAG
└── cli/alt.py                      # CLI：ap alt ingest | score | search
```

**分层契约自检**：
- `quant/alt/` 只依赖标准库、`numpy`、`pandas`、`alphapilot.core`、`alphapilot.quant` → `R1` KEPT。
- `data/alt/` 不依赖 `db`、`llm`、`services` → `R2` KEPT。
- `tools/alt.py` 仅调用 `quant/alt`、`data/alt` 与护栏模块，不碰 `db`/`fastapi`/`langgraph` → `R4` KEPT。
- `pipeline/` 仅读取已预计算并挂载到 `FactorPanel.alt_fields` 的情绪宽表，绝不调用 LLM → `R7` KEPT。
- 全仓库 11 条 `import-linter` 契约继续保持 **11 kept, 0 broken**。

---

## 7. CLI 与 Agent / MCP 集成

### 7.1 CLI（`src/alphapilot/cli/alt.py`）
- `ap alt ingest --source synthetic|eastmoney --start YYYY-MM-DD --end YYYY-MM-DD [--out-dir ...]`：采集并按 15:00 规则对齐落盘；
- `ap alt score --scorer lexicon|llm [--model ...]`：执行情绪打分并写入特征表；
- `ap alt search "<query>" --as-of "YYYY-MM-DD HH:MM" [--symbol 600519] [--top-k 5]`：按指定时间点执行 PIT 研报检索并打印带 `doc_id`/`published_at`/`score` 的可溯源结果。

### 7.2 Research Agent & MCP 集成
- `research` profile 新增 `rag.search_reports` 与 `alt.sentiment_summary` 工具，MCP Server 自动映射为 `rag_search_reports` 与 `alt_sentiment_summary`；
- Research Graph 的 `plan` 节点在面板存在 `alt_fields` 或已配置研报语料时，可按需调用上述工具获取脱敏后的行业/逻辑线索，再经 `code → validate → evaluate → critic → holdout` 完整诚实性流程检验情绪类 DSL 因子（如 `ts_mean(alt_sent, 5)`）。

---

## 8. 测试与 Evals 验收矩阵

| 类别 | 测试用例 | 通过标准 |
|---|---|---|
| **PIT 15:00 边界单测** | `14:59:59`、`15:00:00`、`15:00:01`、周末/节假日、`date_only` 粗粒度日期、naive datetime 拒绝 | 100% 精确映射；naive datetime 抛 `ValueError` |
| **情绪前视与截断等价** | 对情绪宽表运行截断对比与 `lookahead_test`（含 `ts_mean(alt_sent, 5)`） | 截断前后的所有日期 `<= T_cut` 逐字节相等，`lookahead_test == True` |
| **RAG PIT 与 IDF 防泄漏** | 语料含 IS + 未来金丝雀词（canary token）；以 `as_of = is_end 15:00` 查询；追加未来文档重查 | 未来文档召回数为 **0**；追加未来文档前后 `top_k` ID 与分数误差 `< 1e-12` |
| **护栏与脱敏对抗测试** | `research` profile 传入超界 `as_of`；研报正文含日期、股票代码与 Prompt Injection 文本 | 超界 `as_of` 抛 `DataCutoffError`（`S == 0`）；输出无日期/无股票代码/无控制字符与链接 |
| **合成与 LLM 偏差传递** | 合成语料 `is_synthetic=True` 传递；LLM 批打分记录 `knowledge_cutoff` 与 `known_biases` | `promote` 拒绝合成情绪因子；报告自动渲染另类偏差清单 |
| **Postgres 16 集成测试** | Alembic `0002_m8_altdata` 迁移 + 幂等入库 + Postgres PIT 检索 + 情绪查询 | 真实 Postgres 16 全通过 |
| **M8 Evals 验证** | 植入情绪信号面板召回 + 零信号情绪面板 FDR + RAG 越权对抗 | 强情绪信号召回达标，零信号误批准 `V <= 1`，`S == 0` |
| **全局静态与回归检查** | `ruff`、`mypy`、`lint-imports`（11/11 KEPT）、全量离线 pytest、`mkdocs build` | 0 错误、0 回归 |

---

## 9. 诚实性宪章逐条核对清单

- [x] 新增工具（`rag.search_reports`、`alt.sentiment_summary`）均纳入 `ToolGateway`（G1/G5/G6）；基于情绪字段的因子评估全部正常计入全局 `TrialLedger`（原则二）。
- [x] `research` profile 的 RAG 返回结果严格脱敏，不含日期、股票代码与 HOLDOUT 信息（原则三、原则四）。
- [x] 研报正文标记为不可信文本，绝不作为 `faithfulness` 事实表数字来源（原则一）。
- [x] 合成另类数据全程携带 `is_synthetic=True`，禁止上线生产（原则六）。
- [x] 覆盖偏差、卖方乐观偏差、粗时间戳延后与 LLM 历史打分污染均自动写入 `known_biases`（原则四、原则七）。
- [x] 每日流水线（`pipeline/`）零 LLM 调用，仅消费确定性对齐后的情绪特征宽表（`R7`）。
