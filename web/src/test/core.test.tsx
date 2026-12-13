import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render, renderHook, screen } from "@testing-library/react";
import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { useRunEvents } from "../api/sse/useRunEvents";
import { hasMinRole } from "../auth/useCan";
import { SignedNum } from "../components/common/Common";
import { Markdown, enhanceReportTraceability, safeUrlTransform } from "../components/common/Markdown";
import * as fmt from "../lib/format";

describe("lib/format", () => {
  it("handles null, undefined, NaN and numeric edge cases", () => {
    expect(fmt.pct(null)).toBe("—");
    expect(fmt.pct(undefined)).toBe("—");
    expect(fmt.pct(Number.NaN)).toBe("—");
    expect(fmt.pct(0.1234)).toBe("12.34%");
    expect(fmt.signedPct(0.0567)).toBe("+5.67%");
    expect(fmt.signedPct(-0.021)).toBe("-2.10%");
    expect(fmt.signedPct(0)).toBe("0.00%");
    expect(fmt.bp(0.0015)).toBe("15.0 bp");
    expect(fmt.int(123456)).toBe("123,456");
    expect(fmt.float(1.23456, 3)).toBe("1.235");
  });

  it("formats p-values, compact CNY, USD precision, tokens and durations", () => {
    expect(fmt.pvalue(0.00012)).toBe("<0.001");
    expect(fmt.pvalue(0.0423)).toBe("0.042");
    expect(fmt.cny(150_000, true)).toBe("¥15.00 万");
    expect(fmt.cny(-250_000_000, true)).toBe("-¥2.50 亿");
    expect(fmt.usd(0.0045)).toBe("$0.0045");
    expect(fmt.usd(12.345)).toBe("$12.35");
    expect(fmt.tokens(950)).toBe("950");
    expect(fmt.tokens(12_400)).toBe("12.4k");
    expect(fmt.tokens(2_500_000)).toBe("2.50M");
    expect(fmt.dur(450)).toBe("450ms");
    expect(fmt.dur(3200)).toBe("3.2s");
    expect(fmt.dur(125_000)).toBe("2m");
  });
});

describe("SignedNum", () => {
  it("renders arrow and explicit sign for positive, negative, zero and null", () => {
    const { rerender } = render(<SignedNum value={0.0812} kind="pct" />);
    expect(screen.getByText("▲")).toBeInTheDocument();
    expect(screen.getByText("+8.12%")).toBeInTheDocument();

    rerender(<SignedNum value={-0.035} kind="pct" />);
    expect(screen.getByText("▼")).toBeInTheDocument();
    expect(screen.getByText("-3.50%")).toBeInTheDocument();

    rerender(<SignedNum value={0} kind="pct" />);
    expect(screen.getByText("0.00%")).toBeInTheDocument();

    rerender(<SignedNum value={null} kind="pct" />);
    expect(screen.getByText("—")).toBeInTheDocument();
  });
});

describe("Markdown security & ap:// traceability", () => {
  it("renders ap://trial links as clickable buttons and invokes onTrialRef", () => {
    const onTrialRef = vi.fn();
    render(
      <Markdown
        content="主候选 [ICIR=1.82](ap://trial/42?field=icir) 显著高于阈值。"
        onTrialRef={onTrialRef}
      />,
    );
    const btn = screen.getByTestId("trial-ref");
    expect(btn).toHaveTextContent("ICIR=1.82");
    fireEvent.click(btn);
    expect(onTrialRef).toHaveBeenCalledWith(42, "icir");

    const enhanced = enhanceReportTraceability("| 7 | `-ts_std(ret, 20)` | ok |", new Set([7]));
    expect(enhanced).toContain("[#7](ap://trial/7)");
  });

  it("strips dangerous javascript: and data: URLs and never injects raw HTML", () => {
    expect(safeUrlTransform("javascript:alert(1)")).toBe("");
    expect(safeUrlTransform("data:text/html,<script>alert(1)</script>")).toBe("");
    expect(safeUrlTransform("https://example.com/doc")).toBe("https://example.com/doc");
    expect(safeUrlTransform("ap://trial/9?field=ic")).toBe("ap://trial/9?field=ic");

    const { container } = render(
      <Markdown content={'[evil](javascript:alert(1)) <script>window.__xss=1</script>'} />,
    );
    expect(container.querySelector("script")).toBeNull();
    expect(container.querySelector("a[href^='javascript:']")).toBeNull();
  });
});

describe("hasMinRole RBAC hierarchy", () => {
  it("enforces researcher < approver < admin", () => {
    expect(hasMinRole("researcher", "researcher")).toBe(true);
    expect(hasMinRole("researcher", "approver")).toBe(false);
    expect(hasMinRole("approver", "researcher")).toBe(true);
    expect(hasMinRole("approver", "approver")).toBe(true);
    expect(hasMinRole("approver", "admin")).toBe(false);
    expect(hasMinRole("admin", "admin")).toBe(true);
    expect(hasMinRole(null, "researcher")).toBe(false);
  });
});

describe("useRunEvents SSE hook", () => {
  const OriginalEventSource = globalThis.EventSource;

  afterEach(() => {
    globalThis.EventSource = OriginalEventSource;
  });

  it("deduplicates repeated event ids, ignores malformed JSON, and closes on terminal status", () => {
    const listeners = new Map<string, Array<(e: MessageEvent<string>) => void>>();
    const closeSpy = vi.fn();
    let instanceCount = 0;

    class FakeEventSource {
      static readonly CONNECTING = 0;
      static readonly OPEN = 1;
      static readonly CLOSED = 2;
      readyState = 1;
      onopen: (() => void) | null = null;
      onerror: (() => void) | null = null;
      url: string;

      constructor(url: string) {
        this.url = url;
        instanceCount += 1;
      }

      addEventListener(type: string, cb: (e: MessageEvent<string>) => void) {
        const list = listeners.get(type) ?? [];
        list.push(cb);
        listeners.set(type, list);
      }

      close() {
        this.readyState = 2;
        closeSpy();
      }
    }

    globalThis.EventSource = FakeEventSource as unknown as typeof EventSource;

    const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={qc}>{children}</QueryClientProvider>
    );

    const { result } = renderHook(() => useRunEvents("run_test_1", true), { wrapper });
    expect(instanceCount).toBe(1);

    const emit = (type: string, data: string, lastEventId = "") => {
      for (const cb of listeners.get(type) ?? []) {
        cb({ data, lastEventId } as MessageEvent<string>);
      }
    };

    act(() => {
      emit(
        "node_start",
        JSON.stringify({
          id: 1,
          run_id: "run_test_1",
          ts: "2026-12-13T10:00:00Z",
          type: "node_start",
          node: "plan",
          step: 1,
          payload: {},
        }),
        "1",
      );
      // 重复 id=1 必须被去重
      emit(
        "node_start",
        JSON.stringify({
          id: 1,
          run_id: "run_test_1",
          ts: "2026-12-13T10:00:00Z",
          type: "node_start",
          node: "plan",
          step: 1,
          payload: {},
        }),
        "1",
      );
      // 畸形 JSON 不崩溃
      emit("node_start", "{broken-json", "2");
      // 合法 id=2
      emit(
        "tool",
        JSON.stringify({
          id: 2,
          run_id: "run_test_1",
          ts: "2026-12-13T10:00:01Z",
          type: "tool",
          node: "evaluate",
          step: 2,
          payload: { tool: "factor.evaluate", status: "ok" },
        }),
        "2",
      );
    });

    expect(result.current.events).toHaveLength(2);
    expect(result.current.lastId).toBe(2);

    act(() => {
      emit(
        "status",
        JSON.stringify({ run_id: "run_test_1", status: "completed", outcome: "REGISTERED" }),
      );
    });

    expect(result.current.status?.status).toBe("completed");
    expect(result.current.connection).toBe("closed");
    expect(closeSpy).toHaveBeenCalled();
  });
});
