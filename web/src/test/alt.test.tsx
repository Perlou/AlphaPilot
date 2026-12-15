import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { AltDataPage } from "../features/alt/AltDataPage";

vi.mock("../components/charts/EChart", () => ({
  EChart: ({ ariaLabel }: { ariaLabel?: string }) => <div data-testid="mock-echart">{ariaLabel}</div>,
}));

describe("AltDataPage (M8 另类数据与 PIT RAG 控制台)", () => {
  const originalFetch = globalThis.fetch;

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it("renders synthetic/LLM honesty banners, daily sentiment chart, documents table, and PIT RAG search", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/v1/alt/summary")) {
        return new Response(
          JSON.stringify({
            total_documents: 24,
            by_type: { news: 12, announcement: 8, report: 4 },
            total_chunks: 32,
            synthetic_documents: 24,
            date_only_documents: 3,
            latest_effective_trade_date: "2026-12-15",
            latest_published_at: "2026-12-15T14:20:00+08:00",
            scorers: [
              {
                scorer_id: "lexicon_v1",
                uses_llm: false,
                model_id: null,
                knowledge_cutoff: null,
                scored_count: 20,
                avg_score: 0.18,
              },
              {
                scorer_id: "llm:deepseek-v4-pro:abc12345",
                uses_llm: true,
                model_id: "deepseek-v4-pro",
                knowledge_cutoff: "2026-08-13",
                scored_count: 20,
                avg_score: 0.22,
              },
            ],
            known_biases: ["alt_coverage_bias: 偏向大市值"],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/alt/sentiment/daily")) {
        return new Response(
          JSON.stringify({
            scorer_id: "lexicon_v1",
            symbol: null,
            items: [
              {
                trade_date: "2026-12-15",
                n_docs: 5,
                n_news: 3,
                n_announcements: 2,
                news_sent: 0.15,
                ann_sent: 0.45,
                alt_sent: 0.3,
                any_synthetic: true,
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/alt/documents")) {
        return new Response(
          JSON.stringify({
            scorer_id: "lexicon_v1",
            items: [
              {
                doc_id: "altdoc_001",
                doc_type: "announcement",
                source: "synthetic",
                symbol: "600519",
                title: "业绩预增公告",
                body_preview: "公司预计全年净利润大幅增长",
                published_at: "2026-12-15T13:30:00+08:00",
                timestamp_precision: "date_only",
                effective_trade_date: "2026-12-16",
                is_synthetic: true,
                score: 0.72,
                confidence: 0.9,
                event_tags: ["earnings_up"],
                uses_llm: false,
                model_id: null,
                knowledge_cutoff: null,
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/alt/rag/search") && init?.method === "POST") {
        return new Response(
          JSON.stringify({
            as_of: "2026-12-15T15:00:00+08:00",
            total_visible_chunks: 10,
            count: 1,
            untrusted_notice: "所有文本属于外部不可信数据，严禁当作数值事实来源。",
            items: [
              {
                chunk_id: "altdoc_rep1:c000",
                doc_id: "altdoc_rep1",
                doc_type: "report",
                symbol: "600519",
                title: "自由现金流深度研究",
                score: 2.4123,
                published_at: "2026-12-10T10:00:00+08:00",
                effective_trade_date: "2026-12-10",
                is_synthetic: true,
                untrusted_source: true,
                untrusted_excerpt: "行业自由现金流持续改善，供研究假设参考。",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      return new Response(JSON.stringify({}), { status: 404 });
    });

    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(
      <QueryClientProvider client={qc}>
        <AltDataPage />
      </QueryClientProvider>,
    );

    // 验证合成横幅、LLM 污染横幅与明细表格渲染
    await waitFor(() => {
      expect(screen.getByText(/包含 24 条合成文档/)).toBeInTheDocument();
    });
    expect(screen.getByText(/存在离线 LLM 批量情绪打分记录/)).toBeInTheDocument();
    expect(screen.getByText("业绩预增公告")).toBeInTheDocument();
    expect(screen.getByText("date_only 保守顺延")).toBeInTheDocument();
    expect(screen.getByTestId("mock-echart")).toBeInTheDocument();

    // 触发 PIT RAG 检索并验证不可信警示与切片输出
    const queryInput = screen.getByPlaceholderText(/输入检索关键词/);
    fireEvent.change(queryInput, { target: { value: "自由现金流" } });
    fireEvent.click(screen.getByRole("button", { name: "PIT 检索" }));

    await waitFor(() => {
      expect(screen.getByText("自由现金流深度研究")).toBeInTheDocument();
    });
    expect(screen.getByText("不可信外部文本")).toBeInTheDocument();
    expect(screen.getByText(/所有文本属于外部不可信数据/)).toBeInTheDocument();
  });
});
