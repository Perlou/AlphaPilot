import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import type { PaperAccountOut } from "../api/types";
import { PaperAbPanel } from "../features/paper/PaperAbPanel";

vi.mock("../components/charts/EChart", () => ({
  EChart: ({ ariaLabel }: { ariaLabel?: string }) => <div data-testid="mock-ab-chart">{ariaLabel}</div>,
}));

describe("PaperAbPanel (M9 多策略版本并行模拟盘 A/B 对比)", () => {
  const originalFetch = globalThis.fetch;

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.restoreAllMocks();
  });

  it("renders registered experiments, low-power honesty banner, aligned chart and KPI table", async () => {
    const accounts: PaperAccountOut[] = [
      {
        id: "ab-demo-a",
        name: "Champion",
        mode: "forward",
        strategy_version_id: "sv_01",
        strategy_version_seq: 1,
        strategy_version_name: "mq-v1",
        pin_strategy_version: true,
        initial_cash: 1_000_000,
        cash: 200_000,
        last_trade_date: "2026-12-15",
        status: "active",
      },
      {
        id: "ab-demo-b",
        name: "Challenger",
        mode: "forward",
        strategy_version_id: "sv_02",
        strategy_version_seq: 2,
        strategy_version_name: "mq-v2",
        pin_strategy_version: true,
        initial_cash: 1_000_000,
        cash: 180_000,
        last_trade_date: "2026-12-15",
        status: "active",
      },
    ];

    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = typeof input === "string" ? input : input.toString();
      if (url.includes("/api/v1/me")) {
        return new Response(
          JSON.stringify({ id: "u1", username: "admin", display_name: "Admin", role: "admin", auth_kind: "jwt", scopes: [] }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/paper/ab")) {
        return new Response(
          JSON.stringify({
            items: [
              {
                id: "ab_01",
                name: "v1 基线 vs v2 情绪增强",
                champion_account_id: "ab-demo-a",
                challenger_account_id: "ab-demo-b",
                champion_sv_id: "sv_01",
                champion_sv_seq: 1,
                champion_sv_name: "mq-v1",
                challenger_sv_id: "sv_02",
                challenger_sv_seq: 2,
                challenger_sv_name: "mq-v2",
                mode: "forward",
                status: "active",
                notes: "",
                created_by: "u1",
              },
            ],
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        );
      }
      if (url.includes("/api/v1/strategy-versions")) {
        return new Response(JSON.stringify({ items: [] }), {
          status: 200,
          headers: { "Content-Type": "application/json" },
        });
      }
      if (url.includes("/api/v1/paper/compare")) {
        return new Response(
          JSON.stringify({
            champion: accounts[0],
            challenger: accounts[1],
            n_common_days: 15,
            date_start: "2026-11-25",
            date_end: "2026-12-15",
            champion_metrics: {
              n_days: 15,
              cum_return: 0.012,
              ann_return: 0.21,
              ann_vol: 0.12,
              sharpe: 1.75,
              max_drawdown: -0.021,
              total_fees: 320.5,
              avg_turnover: 0.14,
              reconciled_days: 15,
              unreconciled_days: 0,
            },
            challenger_metrics: {
              n_days: 15,
              cum_return: 0.025,
              ann_return: 0.44,
              ann_vol: 0.13,
              sharpe: 3.12,
              max_drawdown: -0.018,
              total_fees: 345.0,
              avg_turnover: 0.16,
              reconciled_days: 15,
              unreconciled_days: 0,
            },
            spread_metrics: {
              cum_excess_return: 0.013,
              ann_excess_return: 0.23,
              tracking_error: 0.05,
              information_ratio: 2.15,
              paired_t_stat: 1.85,
              p_value: 0.064,
              daily_win_rate: 0.6429,
              max_drawdown_diff: 0.003,
              fee_diff: 24.5,
              n_return_obs: 14,
            },
            warnings: [
              {
                code: "low_statistical_power",
                message: "共同交易日仅 15 天（少于 60 天），A/B 收益差异统计功效偏低，禁止仅凭短期模拟盘表现草率切换生产策略。",
              },
            ],
            series: [
              { trade_date: "2026-11-25", champion_nav: 1.0, challenger_nav: 1.0, spread_nav: 1.0, daily_diff: 0.0, bench_nav: 1.0 },
              { trade_date: "2026-12-15", champion_nav: 1.012, challenger_nav: 1.025, spread_nav: 1.0128, daily_diff: 0.002, bench_nav: 1.005 },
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
        <PaperAbPanel accounts={accounts} />
      </QueryClientProvider>,
    );

    await waitFor(() => {
      expect(screen.getByText("v1 基线 vs v2 情绪增强")).toBeInTheDocument();
    });
    expect(screen.getByText(/共同交易日仅 15 天/)).toBeInTheDocument();
    expect(screen.getByTestId("mock-ab-chart")).toBeInTheDocument();
    expect(screen.getByText("2.150")).toBeInTheDocument();
  });
});
