/**
 * M8 另类数据与 Point-in-Time 研报 RAG 控制台页面。
 *
 * 严格遵循诚实性宪章：
 * - 合成语料与 LLM 历史事后打分污染均通过 IntegrityBanner 显式披露；
 * - PIT RAG 检索结果均标明「外部不可信文本」，绝不作为数值事实来源。
 */

import { FileSearch, Filter, ShieldAlert, Sparkles } from "lucide-react";
import { useMemo, useState, type FormEvent } from "react";
import {
  useAltDailySentiment,
  useAltDocuments,
  useAltRagSearch,
  useAltSummary,
} from "../../api/queries";
import type { AltDocType } from "../../api/types";
import { EChart, type EChartsOption } from "../../components/charts/EChart";
import {
  EmptyState,
  ErrorState,
  IntegrityBanner,
  Num,
  PageHeader,
  SignedNum,
  StatTile,
  StatusBadge,
} from "../../components/common/Common";

const DOC_TYPE_LABELS: Record<string, string> = {
  news: "新闻",
  announcement: "公告",
  report: "研报",
};

export function AltDataPage() {
  const [scorerId, setScorerId] = useState("lexicon_v1");
  const [docTypeFilter, setDocTypeFilter] = useState<AltDocType | "">("");
  const [symbolFilter, setSymbolFilter] = useState("");

  // PIT RAG 表单状态
  const [ragQuery, setRagQuery] = useState("");
  const [ragAsOf, setRagAsOf] = useState("");
  const [ragSymbol, setRagSymbol] = useState("");
  const [ragTypes, setRagTypes] = useState<AltDocType[]>(["report", "announcement"]);
  const [ragTopK, setRagTopK] = useState(5);

  const summary = useAltSummary();
  const daily = useAltDailySentiment({ scorer_id: scorerId, symbol: symbolFilter || undefined, limit: 90 });
  const docs = useAltDocuments({
    doc_type: docTypeFilter,
    symbol: symbolFilter || undefined,
    scorer_id: scorerId,
    limit: 60,
  });
  const ragSearch = useAltRagSearch();

  const defaultScorer = {
    scorer_id: "lexicon_v1",
    uses_llm: false,
    model_id: null,
    knowledge_cutoff: null,
    scored_count: 0,
    avg_score: null,
  };

  const availableScorers = useMemo(() => {
    const list = summary.data?.scorers ?? [];
    if (list.length === 0) return [defaultScorer];
    return list;
  }, [summary.data]);

  const activeScorerMeta = availableScorers.find((s) => s.scorer_id === scorerId) ?? availableScorers[0] ?? defaultScorer;
  const anyLlmScorer = (summary.data?.scorers ?? []).some((s) => s.uses_llm);

  const chartOption: EChartsOption = useMemo(() => {
    const items = daily.data?.items ?? [];
    return {
      tooltip: { trigger: "axis" },
      legend: { top: 0, data: ["综合情绪 alt_sent", "公告情绪 ann_sent", "新闻情绪 news_sent", "文档篇数"] },
      grid: { left: 48, right: 48, top: 38, bottom: 28 },
      xAxis: { type: "category", data: items.map((p) => p.trade_date) },
      yAxis: [
        { type: "value", name: "情绪分", min: -1, max: 1 },
        { type: "value", name: "篇数", minInterval: 1 },
      ],
      series: [
        {
          name: "综合情绪 alt_sent",
          type: "line",
          smooth: true,
          data: items.map((p) => p.alt_sent),
          lineStyle: { width: 2.5 },
        },
        {
          name: "公告情绪 ann_sent",
          type: "line",
          smooth: true,
          data: items.map((p) => p.ann_sent),
          lineStyle: { width: 1.5, type: "dashed" },
        },
        {
          name: "新闻情绪 news_sent",
          type: "line",
          smooth: true,
          data: items.map((p) => p.news_sent),
          lineStyle: { width: 1.5, type: "dotted" },
        },
        {
          name: "文档篇数",
          type: "bar",
          yAxisIndex: 1,
          itemStyle: { opacity: 0.25 },
          data: items.map((p) => p.n_docs),
        },
      ],
    };
  }, [daily.data]);

  const toggleRagType = (t: AltDocType) => {
    setRagTypes((prev) => {
      if (prev.includes(t)) {
        return prev.length > 1 ? prev.filter((x) => x !== t) : prev;
      }
      return [...prev, t];
    });
  };

  const handleRagSubmit = (e: FormEvent) => {
    e.preventDefault();
    if (!ragQuery.trim()) return;
    ragSearch.mutate({
      query: ragQuery.trim(),
      as_of: ragAsOf.trim() || null,
      symbol: ragSymbol.trim() || null,
      doc_types: ragTypes,
      top_k: ragTopK,
    });
  };

  return (
    <div className="space-y-5">
      <PageHeader
        title="另类数据与 Point-in-Time RAG"
        subtitle="15:00（Asia/Shanghai）收盘对齐的新闻/公告情绪特征宽表，以及基于可见语料动态 IDF 的防穿越研报检索。"
      />

      {summary.isError && <ErrorState error={summary.error} onRetry={() => void summary.refetch()} />}

      {/* 诚实性横幅：合成语料 / LLM 历史污染 / 已知偏差 */}
      {summary.data && summary.data.synthetic_documents > 0 && (
        <IntegrityBanner
          kind="synthetic"
          message={`当前另类语料库包含 ${summary.data.synthetic_documents} 条合成文档（is_synthetic = true）`}
          details="依据诚实性宪章原则六，基于合成另类数据生成的因子将自动标记为合成，禁止上线至生产策略版本。"
        />
      )}

      {anyLlmScorer && (
        <IntegrityBanner
          kind="contamination"
          message="存在离线 LLM 批量情绪打分记录（uses_llm = true），可能包含模型知识截止日前的事后污染"
          details="每日生产交易流水线严格仅消费确定性词典打分器（lexicon_v1，R7 零 LLM）。"
        />
      )}

      {summary.data && summary.data.known_biases.length > 0 && (
        <IntegrityBanner
          kind="biases"
          message="另类数据已知偏差披露"
          details={summary.data.known_biases.join(" · ")}
        />
      )}

      {/* KPI 概览 */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <StatTile
          label="另类文档总量"
          value={<Num value={summary.data?.total_documents} kind="int" />}
          hint={
            summary.data
              ? `新闻 ${summary.data.by_type.news} · 公告 ${summary.data.by_type.announcement} · 研报 ${summary.data.by_type.report}`
              : "—"
          }
        />
        <StatTile
          label="PIT RAG 索引切片"
          value={<Num value={summary.data?.total_chunks} kind="int" />}
          hint={
            summary.data && summary.data.date_only_documents > 0
              ? `含 ${summary.data.date_only_documents} 条 date_only 保守顺延文档`
              : "全部携带时区精确时间戳"
          }
        />
        <StatTile
          label="最新有效交易日（15:00 PIT）"
          value={<span className="font-mono text-base">{summary.data?.latest_effective_trade_date ?? "—"}</span>}
          hint={summary.data?.latest_published_at ? `最新入库：${summary.data.latest_published_at.slice(0, 19)}` : "尚未入库"}
        />
        <StatTile
          label="当前打分器"
          value={<span className="font-mono text-base">{activeScorerMeta.scorer_id}</span>}
          hint={
            activeScorerMeta.uses_llm
              ? `LLM 离线打分 · cutoff: ${activeScorerMeta.knowledge_cutoff ?? "未知"}`
              : `确定性金融词典（零 LLM 污染）· 已打分 ${activeScorerMeta.scored_count} 条`
          }
        />
      </div>

      {/* 日频情绪趋势图 + 筛选器 */}
      <section className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Sparkles className="h-4 w-4 text-sky-500" />
            <h2 className="text-sm font-semibold text-[var(--ink-1)]">日频情绪趋势（15:00 PIT 对齐）</h2>
          </div>
          <div className="flex flex-wrap items-center gap-2 text-xs">
            <label className="flex items-center gap-1.5 text-[var(--ink-2)]">
              <span>打分器</span>
              <select
                aria-label="选择情绪打分器"
                value={scorerId}
                onChange={(e) => setScorerId(e.target.value)}
                className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2 py-1 text-xs text-[var(--ink-1)]"
              >
                {availableScorers.map((s) => (
                  <option key={s.scorer_id} value={s.scorer_id}>
                    {s.scorer_id} {s.uses_llm ? "(LLM)" : "(确定性)"}
                  </option>
                ))}
              </select>
            </label>
            <input
              type="text"
              value={symbolFilter}
              onChange={(e) => setSymbolFilter(e.target.value)}
              placeholder="按 6 位代码筛选（如 600519）"
              className="w-44 rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1 text-xs text-[var(--ink-1)]"
            />
          </div>
        </div>

        {daily.isError ? (
          <ErrorState error={daily.error} onRetry={() => void daily.refetch()} />
        ) : (daily.data?.items.length ?? 0) === 0 ? (
          <EmptyState
            title="暂无日频情绪序列"
            description="可通过 `ap alt ingest --source synthetic|eastmoney` 与 `ap alt score` 写入新闻公告数据。"
          />
        ) : (
          <EChart option={chartOption} height={260} ariaLabel="日频情绪趋势图" />
        )}
      </section>

      {/* Point-in-Time 研报/公告 RAG 检索面板 */}
      <section className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <FileSearch className="h-4 w-4 text-indigo-500" />
            <h2 className="text-sm font-semibold text-[var(--ink-1)]">Point-in-Time 研报与公告 RAG 检索</h2>
          </div>
          <span className="text-xs text-[var(--ink-muted)]">
            SQL 硬截断 published_at &le; as_of · 动态可见子集 BM25/IDF（零未来词频泄漏）
          </span>
        </div>

        <form onSubmit={handleRagSubmit} className="grid grid-cols-1 gap-2.5 md:grid-cols-12">
          <input
            type="text"
            value={ragQuery}
            onChange={(e) => setRagQuery(e.target.value)}
            placeholder="输入检索关键词（如：业绩预增 回购 自由现金流 低波动）"
            className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-2 text-sm text-[var(--ink-1)] md:col-span-5"
          />
          <input
            type="text"
            value={ragAsOf}
            onChange={(e) => setRagAsOf(e.target.value)}
            placeholder="截止时间 as_of（YYYY-MM-DD 或 ISO+08:00）"
            className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-2 font-mono text-xs text-[var(--ink-1)] md:col-span-3"
          />
          <input
            type="text"
            value={ragSymbol}
            onChange={(e) => setRagSymbol(e.target.value)}
            placeholder="标的（可选）"
            className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-2 font-mono text-xs text-[var(--ink-1)] md:col-span-2"
          />
          <button
            type="submit"
            disabled={ragSearch.isPending || !ragQuery.trim()}
            className="rounded-lg bg-slate-900 px-3 py-2 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50 dark:bg-sky-600 dark:hover:bg-sky-500 md:col-span-2"
          >
            {ragSearch.isPending ? "检索中…" : "PIT 检索"}
          </button>

          <div className="flex flex-wrap items-center gap-3 text-xs text-[var(--ink-2)] md:col-span-12">
            <span className="text-[var(--ink-muted)]">文档类别：</span>
            {(["report", "announcement", "news"] as AltDocType[]).map((t) => (
              <label key={t} className="inline-flex cursor-pointer items-center gap-1">
                <input
                  type="checkbox"
                  checked={ragTypes.includes(t)}
                  onChange={() => toggleRagType(t)}
                  className="rounded"
                />
                <span>{DOC_TYPE_LABELS[t]}</span>
              </label>
            ))}
            <label className="ml-auto inline-flex items-center gap-1.5">
              <span className="text-[var(--ink-muted)]">Top-K</span>
              <input
                type="number"
                min={1}
                max={20}
                value={ragTopK}
                onChange={(e) => setRagTopK(Math.max(1, Math.min(20, Number(e.target.value) || 5)))}
                className="w-16 rounded border border-[var(--border-1)] bg-[var(--surface-1)] px-2 py-0.5 text-xs tabular-nums"
              />
            </label>
          </div>
        </form>

        {ragSearch.isError && (
          <div className="mt-3">
            <ErrorState error={ragSearch.error} />
          </div>
        )}

        {ragSearch.data && (
          <div className="mt-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-amber-300 bg-amber-50/80 px-3 py-2 text-xs text-amber-950">
              <span className="inline-flex items-center gap-1.5 font-medium">
                <ShieldAlert className="h-3.5 w-3.5 shrink-0" />
                {ragSearch.data.untrusted_notice}
              </span>
              <span className="font-mono opacity-85">
                as_of={ragSearch.data.as_of.slice(0, 19)} · 可见切片 {ragSearch.data.total_visible_chunks} · 命中{" "}
                {ragSearch.data.count}
              </span>
            </div>

            {ragSearch.data.items.length === 0 ? (
              <EmptyState title="未命中符合截止时间与关键词的切片" />
            ) : (
              <div className="space-y-2">
                {ragSearch.data.items.map((hit) => (
                  <div
                    key={hit.chunk_id}
                    className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] p-3 text-xs"
                  >
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="flex flex-wrap items-center gap-2">
                        <StatusBadge status={hit.doc_type} labelMap={DOC_TYPE_LABELS} />
                        {hit.symbol && <span className="font-mono font-semibold text-[var(--ink-1)]">{hit.symbol}</span>}
                        <span className="font-medium text-[var(--ink-1)]">{hit.title || hit.doc_id}</span>
                        {hit.is_synthetic && (
                          <span className="rounded bg-red-100 px-1.5 py-0.5 text-[10px] font-semibold text-red-800">
                            合成数据
                          </span>
                        )}
                        <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[10px] font-medium text-amber-900">
                          不可信外部文本
                        </span>
                      </div>
                      <div className="flex items-center gap-3 font-mono text-[11px] text-[var(--ink-muted)]">
                        <span>BM25: {hit.score.toFixed(4)}</span>
                        <span>发布: {hit.published_at.slice(0, 16)}</span>
                        <span>生效日: {hit.effective_trade_date ?? "—"}</span>
                      </div>
                    </div>
                    <p className="mt-2 leading-relaxed text-[var(--ink-2)]">{hit.untrusted_excerpt}</p>
                    <div className="mt-1.5 font-mono text-[10px] text-[var(--ink-muted)]">
                      chunk_id: {hit.chunk_id} · doc_id: {hit.doc_id}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </section>

      {/* 另类文档与情绪明细表 */}
      <section className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Filter className="h-4 w-4 text-[var(--ink-muted)]" />
            <h2 className="text-sm font-semibold text-[var(--ink-1)]">另类文档与情绪明细</h2>
          </div>
          <div className="flex items-center gap-1.5 text-xs">
            {(["", "news", "announcement", "report"] as Array<AltDocType | "">).map((t) => (
              <button
                key={t || "all"}
                type="button"
                onClick={() => setDocTypeFilter(t)}
                className={`rounded-lg px-2.5 py-1 font-medium ${
                  docTypeFilter === t
                    ? "bg-slate-900 text-white dark:bg-sky-600"
                    : "border border-[var(--border-1)] bg-[var(--surface-1)] text-[var(--ink-2)] hover:text-[var(--ink-1)]"
                }`}
              >
                {t === "" ? "全部" : DOC_TYPE_LABELS[t]}
              </button>
            ))}
          </div>
        </div>

        {docs.isError ? (
          <ErrorState error={docs.error} onRetry={() => void docs.refetch()} />
        ) : (docs.data?.items.length ?? 0) === 0 ? (
          <EmptyState
            title="暂无另类文档记录"
            description="使用 `ap alt ingest` 入库新闻、公告或研报后将在此展示 15:00 PIT 对齐明细。"
          />
        ) : (
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-left text-xs">
              <thead>
                <tr className="border-b border-[var(--border-1)] text-[var(--ink-muted)]">
                  <th className="py-2 pr-3 font-medium">类别</th>
                  <th className="py-2 pr-3 font-medium">标的</th>
                  <th className="py-2 pr-3 font-medium">标题与摘要</th>
                  <th className="py-2 pr-3 font-medium">发布时间（CST）</th>
                  <th className="py-2 pr-3 font-medium">有效交易日</th>
                  <th className="py-2 pr-3 text-right font-medium">情绪分</th>
                  <th className="py-2 font-medium">标签</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-1)]">
                {docs.data?.items.map((d) => (
                  <tr key={d.doc_id} className="align-top hover:bg-[var(--surface-1)]/60">
                    <td className="py-2.5 pr-3 whitespace-nowrap">
                      <StatusBadge status={d.doc_type} labelMap={DOC_TYPE_LABELS} />
                    </td>
                    <td className="py-2.5 pr-3 font-mono text-[var(--ink-1)] whitespace-nowrap">
                      {d.symbol ?? "宏观/行业"}
                    </td>
                    <td className="max-w-md py-2.5 pr-3">
                      <div className="font-medium text-[var(--ink-1)]">{d.title}</div>
                      <div className="mt-0.5 line-clamp-2 text-[11px] text-[var(--ink-muted)]">{d.body_preview}</div>
                    </td>
                    <td className="py-2.5 pr-3 font-mono whitespace-nowrap text-[var(--ink-2)]">
                      <div>{d.published_at.slice(0, 16)}</div>
                      {d.timestamp_precision === "date_only" && (
                        <span className="mt-0.5 inline-block rounded bg-amber-100 px-1 text-[10px] text-amber-900">
                          date_only 保守顺延
                        </span>
                      )}
                    </td>
                    <td className="py-2.5 pr-3 font-mono whitespace-nowrap text-[var(--ink-1)]">
                      {d.effective_trade_date ?? "—"}
                    </td>
                    <td className="py-2.5 pr-3 text-right whitespace-nowrap">
                      <SignedNum value={d.score} kind="float" digits={3} />
                    </td>
                    <td className="py-2.5">
                      <div className="flex flex-wrap gap-1">
                        {d.is_synthetic && (
                          <span className="rounded bg-red-100 px-1.5 py-0.5 text-[10px] font-semibold text-red-800">
                            合成
                          </span>
                        )}
                        {d.event_tags.map((tag) => (
                          <span
                            key={tag}
                            className="rounded border border-[var(--border-1)] bg-[var(--surface-1)] px-1.5 py-0.5 text-[10px] text-[var(--ink-2)]"
                          >
                            {tag}
                          </span>
                        ))}
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </section>
    </div>
  );
}
