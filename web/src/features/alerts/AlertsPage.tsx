/**
 * 告警与监控日报页（frontend.md §6.8）。
 */

import { useSearchParams } from "react-router";
import { useAckAlert, useAlerts, useDailyReport, useDailyReports } from "../../api/queries";
import { useCan } from "../../auth/useCan";
import {
  EmptyState,
  IntegrityBanner,
  PageHeader,
  StatusBadge,
} from "../../components/common/Common";
import { Markdown } from "../../components/common/Markdown";
import { formatDateTime } from "../../lib/format";

export function AlertsPage() {
  const [params, setParams] = useSearchParams();
  const tab = (params.get("tab") ?? "report") as "report" | "alerts";
  const selectedDate = params.get("date");
  const severity = params.get("severity") ?? "";
  const status = params.get("status") ?? "open";
  const can = useCan();

  const { data: reportsList } = useDailyReports();
  const activeDate = selectedDate || reportsList?.items[0]?.trade_date || null;
  const { data: report } = useDailyReport(activeDate);
  const { data: alertsData } = useAlerts({
    status: status === "all" ? undefined : status,
    severity: severity || undefined,
  });
  const ackAlert = useAckAlert();

  return (
    <div className="space-y-4">
      <PageHeader
        title="告警与监控日报"
        subtitle="每日收盘后由 Monitor Graph 自动生成的复盘日报与系统告警中心"
      />

      <div className="flex gap-2 border-b border-[var(--border-1)]">
        {[
          { id: "report" as const, label: "监控日报" },
          { id: "alerts" as const, label: `告警列表 (${alertsData?.items.length ?? 0})` },
        ].map((t) => (
          <button
            key={t.id}
            type="button"
            onClick={() => {
              const next = new URLSearchParams(params);
              next.set("tab", t.id);
              setParams(next);
            }}
            className={`border-b-2 px-4 py-2 text-sm font-medium ${
              tab === t.id
                ? "border-slate-900 text-[var(--ink-1)] dark:border-sky-400"
                : "border-transparent text-[var(--ink-muted)]"
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {tab === "report" ? (
        <div className="grid gap-4 lg:grid-cols-12">
          <div className="space-y-1.5 lg:col-span-3">
            {(reportsList?.items.length ?? 0) === 0 ? (
              <EmptyState title="暂无日报" description="每日流水线运行后将自动生成监控日报。" />
            ) : (
              reportsList?.items.map((r) => (
                <button
                  key={r.trade_date}
                  type="button"
                  onClick={() => {
                    const next = new URLSearchParams(params);
                    next.set("date", r.trade_date);
                    setParams(next);
                  }}
                  className={`flex w-full items-center justify-between rounded-lg border px-3 py-2 text-xs ${
                    r.trade_date === activeDate
                      ? "border-slate-900 bg-[var(--surface-2)] font-semibold dark:border-sky-400"
                      : "border-[var(--border-1)] bg-[var(--surface-1)]"
                  }`}
                >
                  <span className="font-mono">{r.trade_date}</span>
                  <span>{r.faithfulness_passed ? "✓" : "✕"}</span>
                </button>
              ))
            )}
          </div>
          <div className="lg:col-span-9">
            {report ? (
              <div className="space-y-3 rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-5">
                {!report.faithfulness_passed && (
                  <IntegrityBanner
                    kind="faithfulness"
                    message={`日报未通过数字核验：发现 ${report.faithfulness_issues.length} 个问题`}
                  />
                )}
                <Markdown content={report.markdown} />
              </div>
            ) : (
              <EmptyState title="请选择日期查看监控日报" />
            )}
          </div>
        </div>
      ) : (
        <div className="space-y-3">
          <div className="flex flex-wrap gap-2">
            <select
              value={status}
              onChange={(e) => {
                const next = new URLSearchParams(params);
                next.set("status", e.target.value);
                setParams(next);
              }}
              className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-2)] px-3 py-1.5 text-xs"
            >
              <option value="open">未处理 (open)</option>
              <option value="acked">已确认 (acked)</option>
              <option value="resolved">已解决 (resolved)</option>
              <option value="all">全部</option>
            </select>
            <select
              value={severity}
              onChange={(e) => {
                const next = new URLSearchParams(params);
                if (e.target.value) next.set("severity", e.target.value);
                else next.delete("severity");
                setParams(next);
              }}
              className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-2)] px-3 py-1.5 text-xs"
            >
              <option value="">全部级别</option>
              <option value="P0">P0</option>
              <option value="P1">P1</option>
              <option value="P2">P2</option>
              <option value="P3">P3</option>
            </select>
          </div>

          {(alertsData?.items.length ?? 0) === 0 ? (
            <EmptyState title="暂无匹配告警" />
          ) : (
            <div className="overflow-x-auto rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)]">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-[var(--border-1)] bg-[var(--surface-1)] text-[var(--ink-muted)]">
                  <tr>
                    <th className="px-3 py-2">级别</th>
                    <th className="px-3 py-2">标题</th>
                    <th className="px-3 py-2">来源</th>
                    <th className="px-3 py-2">次数</th>
                    <th className="px-3 py-2">最近出现</th>
                    <th className="px-3 py-2">状态</th>
                    <th className="px-3 py-2">操作</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--border-1)]">
                  {alertsData?.items.map((a) => (
                    <tr key={a.id}>
                      <td className="px-3 py-2"><StatusBadge status={a.severity} /></td>
                      <td className="px-3 py-2 font-medium">{a.title}</td>
                      <td className="px-3 py-2 font-mono">{a.source}</td>
                      <td className="px-3 py-2 tabular-nums">{a.count}</td>
                      <td className="px-3 py-2 text-[var(--ink-muted)]">{formatDateTime(a.last_seen)}</td>
                      <td className="px-3 py-2"><StatusBadge status={a.status} /></td>
                      <td className="px-3 py-2">
                        {a.status === "open" && (
                          <button
                            type="button"
                            disabled={!can("approver") || ackAlert.isPending}
                            title={!can("approver") ? "需要 approver 及以上角色" : undefined}
                            onClick={() => void ackAlert.mutateAsync(a.id)}
                            className="rounded border border-[var(--border-1)] px-2 py-1 text-[11px] hover:bg-[var(--surface-0)] disabled:opacity-40"
                          >
                            确认
                          </button>
                        )}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
