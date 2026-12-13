/**
 * 总览仪表盘（frontend.md §6.1）。
 */

import { ArrowRight } from "lucide-react";
import { Link } from "react-router";
import {
  useAlerts,
  useApprovals,
  useKillSwitch,
  useLLMUsage,
  usePaperNav,
  usePaperRecon,
  usePipelineRuns,
  useRuns,
} from "../../api/queries";
import { EChart } from "../../components/charts/EChart";
import { EmptyState, Num, PageHeader, StatusBadge } from "../../components/common/Common";
import { APPROVAL_KIND_LABEL, RUN_STATUS_LABEL, labelOf } from "../../i18n/enums";
import { formatTime, usd } from "../../lib/format";

export function DashboardPage() {
  const { data: pipeline } = usePipelineRuns();
  const { data: pendingApvs } = useApprovals({ status: "pending", limit: 20 });
  const { data: ks } = useKillSwitch();
  const { data: recon } = usePaperRecon("paper-main");
  const { data: navData } = usePaperNav("paper-main");
  const { data: openAlerts } = useAlerts({ status: "open", limit: 5 });
  const { data: usage } = useLLMUsage();
  const { data: recentRuns } = useRuns({ limit: 5 });

  const latestPipe = pipeline?.items[0];
  const pendingList = pendingApvs?.items ?? [];
  const kindCounts: Record<string, number> = {};
  for (const a of pendingList) {
    kindCounts[a.kind] = (kindCounts[a.kind] ?? 0) + 1;
  }

  const navItems = navData?.items ?? [];
  const navChartOption = {
    grid: { left: 46, right: 16, top: 20, bottom: 26 },
    tooltip: { trigger: "axis" },
    xAxis: { type: "category", data: navItems.map((i) => i.trade_date) },
    yAxis: { type: "value", scale: true },
    series: [
      {
        name: "策略 NAV",
        type: "line",
        data: navItems.map((i) => i.nav),
        showSymbol: false,
        lineStyle: { width: 2, color: "#2a78d6" },
      },
      {
        name: "基准",
        type: "line",
        data: navItems.map((i) => i.bench_nav),
        showSymbol: false,
        lineStyle: { width: 2, type: "dashed", color: "#898781" },
      },
    ],
  };

  const dayMap = new Map<string, number>();
  for (const row of usage?.by_day ?? []) {
    dayMap.set(row.day, (dayMap.get(row.day) ?? 0) + row.cost_usd);
  }
  const spendDays = Array.from(dayMap.keys()).sort();
  const spendVals = spendDays.map((d) => Number((dayMap.get(d) ?? 0).toFixed(4)));
  const spendOption = {
    grid: { left: 48, right: 16, top: 22, bottom: 26 },
    tooltip: { trigger: "axis" },
    xAxis: { type: "category", data: spendDays },
    yAxis: { type: "value" },
    series: [
      {
        name: "每日花费 (USD)",
        type: "bar",
        data: spendVals,
        itemStyle: { color: "#2a78d6" },
        markLine: usage?.daily_usd_cap
          ? {
              silent: true,
              data: [{ yAxis: usage.daily_usd_cap, name: "日上限" }],
              lineStyle: { color: "#d03b3b", type: "dashed" },
            }
          : undefined,
      },
    ],
  };

  return (
    <div className="space-y-5">
      <PageHeader
        title="控制台总览"
        subtitle="每日流水线状态、待人工审批事项、模拟盘健康度与 LLM 成本监控"
        actions={
          <Link
            to="/runs?new=1"
            className="rounded-lg bg-slate-900 px-3.5 py-2 text-xs font-medium text-white hover:bg-slate-800 dark:bg-sky-600"
          >
            + 新建研究任务
          </Link>
        }
      />

      {/* 第一行三卡片 */}
      <div className="grid gap-4 md:grid-cols-3">
        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold">每日流水线</h2>
            <Link to="/alerts" className="inline-flex items-center gap-1 text-xs text-sky-600 hover:underline">
              查看日报 <ArrowRight className="h-3 w-3" />
            </Link>
          </div>
          {latestPipe ? (
            <div className="mt-3 space-y-2 text-xs">
              <div className="flex items-center justify-between">
                <span className="font-mono text-[var(--ink-2)]">{latestPipe.trade_date}</span>
                <StatusBadge status={latestPipe.status} />
              </div>
              <div className="flex flex-wrap gap-1.5">
                {latestPipe.steps.map((s, idx) => (
                  <span
                    key={idx}
                    className="rounded border border-[var(--border-1)] bg-[var(--surface-1)] px-2 py-0.5 text-[11px]"
                  >
                    {s.step ?? `step-${idx}`}: {s.status ?? "ok"}
                  </span>
                ))}
              </div>
            </div>
          ) : (
            <p className="mt-3 text-xs text-[var(--ink-muted)]">暂无流水线运行记录（非交易日或尚未启用每日流水线）。</p>
          )}
        </div>

        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold">待审批事项 ({pendingList.length})</h2>
            <Link to="/approvals" className="inline-flex items-center gap-1 text-xs text-sky-600 hover:underline">
              去审批中心 <ArrowRight className="h-3 w-3" />
            </Link>
          </div>
          <div className="mt-3 grid grid-cols-2 gap-2 text-xs">
            {(["holdout", "register", "promote", "ops_action"] as const).map((k) => (
              <div
                key={k}
                className="flex items-center justify-between rounded-lg bg-[var(--surface-1)] px-2.5 py-1.5"
              >
                <span className="text-[var(--ink-2)]">{labelOf(APPROVAL_KIND_LABEL, k)}</span>
                <span className="font-semibold tabular-nums">{kindCounts[k] ?? 0}</span>
              </div>
            ))}
          </div>
        </div>

        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
          <div className="flex items-center justify-between">
            <h2 className="text-sm font-semibold">交易与对账状态</h2>
            <Link to="/paper" className="inline-flex items-center gap-1 text-xs text-sky-600 hover:underline">
              模拟盘 <ArrowRight className="h-3 w-3" />
            </Link>
          </div>
          <div className="mt-3 space-y-2 text-xs">
            <div className="flex items-center justify-between">
              <span className="text-[var(--ink-2)]">Kill-switch</span>
              <span className={ks?.engaged ? "font-semibold text-red-600" : "font-medium text-emerald-700"}>
                {ks?.engaged ? "⛔ 交易已暂停" : "● 交易正常"}
              </span>
            </div>
            <div className="flex items-center justify-between">
              <span className="text-[var(--ink-2)]">最近对账</span>
              <span className="font-mono">
                {recon?.trade_date ? `${recon.trade_date} (${recon.status})` : "尚无对账记录"}
              </span>
            </div>
          </div>
        </div>
      </div>

      {/* 第二行：NAV 图 + 未处理告警 */}
      <div className="grid gap-4 lg:grid-cols-3">
        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 lg:col-span-2">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="text-sm font-semibold">模拟盘 NAV vs 基准</h2>
            <Link to="/paper" className="text-xs text-sky-600 hover:underline">
              详情 →
            </Link>
          </div>
          {navItems.length > 0 ? (
            <EChart option={navChartOption} height={220} ariaLabel="模拟盘净值与基准对比折线图" />
          ) : (
            <EmptyState
              title="暂无模拟盘净值数据"
              description="上线批准后的因子并生成策略版本后，每日流水线将自动产出净值曲线。"
              action={
                <Link to="/factors" className="rounded-lg border border-[var(--border-1)] px-3 py-1.5 text-xs hover:bg-[var(--surface-0)]">
                  前往因子库
                </Link>
              }
            />
          )}
        </div>

        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="text-sm font-semibold">未处理告警</h2>
            <Link to="/alerts?tab=alerts" className="text-xs text-sky-600 hover:underline">
              全部告警 →
            </Link>
          </div>
          {(openAlerts?.items.length ?? 0) > 0 ? (
            <ul className="space-y-2 text-xs">
              {openAlerts?.items.map((al) => (
                <li key={al.id} className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] p-2.5">
                  <div className="flex items-center justify-between gap-2">
                    <StatusBadge status={al.severity} />
                    <span className="text-[11px] text-[var(--ink-muted)]">{formatTime(al.last_seen)}</span>
                  </div>
                  <div className="mt-1 font-medium text-[var(--ink-1)]">{al.title}</div>
                </li>
              ))}
            </ul>
          ) : (
            <EmptyState title="当前无未处理告警" description="系统运行健康。" />
          )}
        </div>
      </div>

      {/* 第三行：LLM 30 天花费 + 最近任务 */}
      <div className="grid gap-4 lg:grid-cols-3">
        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 lg:col-span-2">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="text-sm font-semibold">LLM 花费（近 30 天）</h2>
            <span className="text-xs text-[var(--ink-2)] tabular-nums">
              累计 {usd(usage?.totals.cost_usd ?? 0)} · 日上限 {usd(usage?.daily_usd_cap ?? 50)}
            </span>
          </div>
          {spendDays.length > 0 ? (
            <EChart option={spendOption} height={200} ariaLabel="近30天LLM每日花费柱状图" />
          ) : (
            <EmptyState title="暂无 LLM 调用费用记录" description="发起研究任务后将在此统计调用成本与缓存命中率。" />
          )}
        </div>

        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
          <div className="mb-2 flex items-center justify-between">
            <h2 className="text-sm font-semibold">最近研究任务</h2>
            <Link to="/runs" className="text-xs text-sky-600 hover:underline">
              全部任务 →
            </Link>
          </div>
          {(recentRuns?.items.length ?? 0) > 0 ? (
            <ul className="space-y-2 text-xs">
              {recentRuns?.items.map((r) => (
                <li key={r.id}>
                  <Link
                    to={`/runs/${r.id}`}
                    className="block rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] p-2.5 hover:border-sky-400"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <span className="font-mono text-[11px] text-[var(--ink-muted)]">{r.id.slice(0, 14)}…</span>
                      <StatusBadge status={r.status} labelMap={RUN_STATUS_LABEL} />
                    </div>
                    <div className="mt-1 truncate font-medium text-[var(--ink-1)]">{r.goal}</div>
                    <div className="mt-1 flex items-center justify-between text-[11px] text-[var(--ink-muted)]">
                      <span>
                        trial {r.budget.trials_used}/{r.budget.max_trials}
                      </span>
                      <Num value={r.budget.llm_cost_usd} kind="usd" />
                    </div>
                  </Link>
                </li>
              ))}
            </ul>
          ) : (
            <EmptyState title="尚未创建研究任务" />
          )}
        </div>
      </div>
    </div>
  );
}
