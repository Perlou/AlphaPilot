/**
 * 安全 Markdown 渲染器（禁止 rehype-raw 防 XSS；支持 ap://trial/{id}?field= 数字溯源链接；frontend.md §6.3）。
 */

import ReactMarkdown from "react-markdown";
import remarkGfm from "remark-gfm";

const ALLOWED_PROTOCOLS = new Set(["http:", "https:", "ap:"]);

/**
 * 将报告中的 Trial 表格行（`| 12 |`）增强为可点击的 `ap://trial/12` 溯源链接（不改动代码块与已有链接）。
 */
export function enhanceReportTraceability(markdown: string, knownTrialIds: ReadonlySet<number>): string {
  if (knownTrialIds.size === 0) return markdown;
  return markdown
    .split("\n")
    .map((line) => {
      // 匹配 FactStore._table_trials 生成的表格行：| 12 | `expr` | ...
      const m = line.match(/^\|\s*(\d+)\s*\|(.*)$/);
      if (m) {
        const tid = Number(m[1]);
        if (knownTrialIds.has(tid)) {
          return `| [#${tid}](ap://trial/${tid}) |${m[2]}`;
        }
      }
      return line;
    })
    .join("\n");
}

export function safeUrlTransform(url: string): string {
  const trimmed = url.trim();
  if (trimmed.startsWith("/") || trimmed.startsWith("#")) return trimmed;
  try {
    const parsed = new URL(trimmed);
    if (ALLOWED_PROTOCOLS.has(parsed.protocol)) {
      return trimmed;
    }
    return "";
  } catch {
    return "";
  }
}

export function Markdown({
  content,
  onTrialRef,
  onBacktestRef,
}: {
  content: string;
  onTrialRef?: (trialId: number, field?: string) => void;
  onBacktestRef?: (backtestId: string) => void;
}) {
  return (
    <div className="prose prose-sm max-w-none text-[var(--ink-1)] [&_a]:text-blue-600 [&_code]:rounded [&_code]:bg-[var(--surface-0)] [&_code]:px-1 [&_code]:py-0.5 [&_h1]:text-lg [&_h1]:font-bold [&_h2]:mt-5 [&_h2]:mb-2 [&_h2]:text-base [&_h2]:font-semibold [&_p]:my-2 [&_table]:w-full [&_table]:border-collapse [&_td]:border [&_td]:border-[var(--border-1)] [&_td]:px-2 [&_td]:py-1 [&_th]:border [&_th]:border-[var(--border-1)] [&_th]:bg-[var(--surface-0)] [&_th]:px-2 [&_th]:py-1">
      <ReactMarkdown
        remarkPlugins={[remarkGfm]}
        urlTransform={safeUrlTransform}
        components={{
          a: ({ href, children }) => {
            if (!href) return <span>{children}</span>;
            if (href.startsWith("ap://trial/")) {
              const rest = href.slice("ap://trial/".length);
              const [idPart, queryPart] = rest.split("?");
              const trialId = Number(idPart);
              const params = new URLSearchParams(queryPart ?? "");
              const field = params.get("field") ?? undefined;
              return (
                <button
                  type="button"
                  data-testid="trial-ref"
                  data-trial-id={String(trialId)}
                  title={`溯源：trial #${trialId}${field ? ` · ${field}` : ""}`}
                  onClick={() => {
                    if (Number.isFinite(trialId) && onTrialRef) onTrialRef(trialId, field);
                  }}
                  className="mx-0.5 inline border-b border-dashed border-[var(--series-1)] font-mono text-[var(--series-1)] tabular-nums hover:bg-blue-500/10"
                >
                  {children}
                </button>
              );
            }
            if (href.startsWith("ap://backtest/")) {
              const btId = href.slice("ap://backtest/".length).split("?")[0] ?? "";
              return (
                <button
                  type="button"
                  data-testid="backtest-ref"
                  onClick={() => onBacktestRef?.(btId)}
                  className="mx-0.5 inline border-b border-dashed border-[var(--series-3)] font-mono text-[var(--series-3)] hover:bg-emerald-500/10"
                >
                  {children}
                </button>
              );
            }
            return (
              <a href={href} target="_blank" rel="noreferrer noopener" className="underline">
                {children}
              </a>
            );
          },
        }}
      >
        {content}
      </ReactMarkdown>
    </div>
  );
}
