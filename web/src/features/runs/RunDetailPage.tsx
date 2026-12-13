/**
 * Run 详情页：实时 SSE 时间线 + 节点泳道 + Trials 表（支持 ?trial= 高亮溯源）+ 报告 Markdown 溯源（frontend.md §6.3）。
 */

import { ChevronDown, ChevronRight, Download, ShieldAlert, XCircle } from "lucide-react";
import { useEffect, useState } from "react";
import { Link, useNavigate, useParams, useSearchParams } from "react-router";
import {
  useCancelRun,
  useMe,
  useRunDetail,
  useRunReport,
  useRunTrials,
} from "../../api/queries";
import { PERSISTED_EVENT_TYPES, type RunEvent } from "../../api/sse/events";
import { useRunEvents } from "../../api/sse/useRunEvents";
import {
  CopyButton,
  EmptyState,
  ErrorState,
  EvidenceBadge,
  IntegrityBanner,
  Num,
  PageHeader,
  StatusBadge,
} from "../../components/common/Common";
import { Markdown, enhanceReportTraceability } from "../../components/common/Markdown";
import { RUN_OUTCOME_LABEL, RUN_STATUS_LABEL } from "../../i18n/enums";
import { dur, formatTime, usd } from "../../lib/format";

function EventRow({
  ev,
  onJumpTrial,
}: {
  ev: RunEvent;
  onJumpTrial: (trialId: number) => void;
}) {
  const [expanded, setExpanded] = useState(false);
  const p = ev.payload;

  const renderSummary = () => {
    switch (ev.type) {
      case "node_start":
        return (
          <span className="font-semibold text-[var(--ink-1)]">
            ▶ {ev.node ?? "node"} 开始{p.resumed ? "（已恢复）" : ""}
          </span>
        );
      case "node_end":
        return (
          <span className="font-medium text-[var(--ink-1)]">
            ■ {ev.node ?? "node"} 结束 · {dur(typeof p.duration_ms === "number" ? p.duration_ms : null)}
            {typeof p.route === "string" ? ` → ${p.route}` : ""}
          </span>
        );
      case "llm":
        return (
          <span className="text-[var(--ink-2)]">
            🤖 LLM {String(p.kind ?? "call")} · {String(p.role ?? "")} · {String(p.model ?? "")}
            {typeof p.cost_usd === "number" ? ` · ${usd(p.cost_usd)}` : ""}
          </span>
        );
      case "tool": {
        const tid = typeof p.trial_id === "number" ? p.trial_id : null;
        return (
          <span className="inline-flex flex-wrap items-center gap-2 text-[var(--ink-2)]">
            <span>
              🔧 {String(p.tool ?? "")} · {p.ok === false ? "失败" : "ok"}
              {typeof p.duration_ms === "number" ? ` · ${dur(p.duration_ms)}` : ""}
            </span>
            {p.counted_trial === true && (
              <span className="rounded bg-blue-100 px-1.5 py-0.5 text-[10px] font-medium text-blue-800">
                计入 trial
              </span>
            )}
            {tid !== null && (
              <button
                type="button"
                onClick={() => onJumpTrial(tid)}
                className="font-mono text-[11px] text-sky-600 hover:underline"
              >
                → trial #{tid}
              </button>
            )}
          </span>
        );
      }
      case "interrupt": {
        const apvId = typeof p.approval_id === "string" ? p.approval_id : "";
        const gate = String(p.gate ?? "");
        return (
          <span className="inline-flex flex-wrap items-center gap-2 font-medium text-amber-800">
            <span>
              ⏸ interrupt {String(p.kind ?? "enter")} · gate {gate} {apvId ? `· ${apvId}` : ""}
            </span>
            {p.kind !== "resume" && (
              <Link
                to={apvId ? `/approvals?id=${encodeURIComponent(apvId)}` : "/approvals?status=pending"}
                className="rounded bg-amber-500 px-2 py-0.5 text-[11px] text-white hover:bg-amber-600"
              >
                去审批
              </Link>
            )}
          </span>
        );
      }
      case "guardrail":
        return (
          <span className="inline-flex items-center gap-1.5 font-medium text-red-700">
            <ShieldAlert className="h-3.5 w-3.5" />
            <span>
              护栏 {String(p.code ?? "")} · {String(p.message ?? "")}
            </span>
          </span>
        );
      case "error":
        return (
          <span className="font-medium text-red-700">
            ✕ {String(p.exc_type ?? "Error")}: {String(p.message ?? "")}
          </span>
        );
    }
  };

  return (
    <div
      className={`rounded-lg border px-3 py-2 text-xs ${
        ev.type === "guardrail" || ev.type === "error"
          ? "border-red-200 bg-red-50/50"
          : ev.type === "interrupt"
            ? "border-amber-200 bg-amber-50/50"
            : "border-[var(--border-1)] bg-[var(--surface-1)]"
      }`}
    >
      <div className="flex items-start justify-between gap-2">
        <div className="flex items-start gap-2.5">
          <span className="shrink-0 font-mono text-[11px] text-[var(--ink-muted)] tabular-nums">
            #{ev.id} {formatTime(ev.ts)}
          </span>
          <div>{renderSummary()}</div>
        </div>
        <button
          type="button"
          aria-label="展开事件载荷"
          onClick={() => setExpanded((v) => !v)}
          className="rounded p-0.5 text-[var(--ink-muted)] hover:bg-[var(--surface-0)]"
        >
          {expanded ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
        </button>
      </div>
      {expanded && (
        <pre className="mt-2 overflow-x-auto rounded bg-[var(--surface-0)] p-2 font-mono text-[11px] text-[var(--ink-2)]">
          {JSON.stringify(ev.payload, null, 2)}
        </pre>
      )}
    </div>
  );
}

export function RunDetailPage() {
  const { runId = "" } = useParams();
  const navigate = useNavigate();
  const [params, setParams] = useSearchParams();
  const activeTab = (params.get("tab") ?? "timeline") as "timeline" | "trials" | "report";
  const highlightTrial = Number(params.get("trial") ?? "");
  const highlightField = params.get("field") ?? "";

  const { data: me } = useMe();
  const { data: run, isLoading, error, refetch } = useRunDetail(runId);
  const { data: trialsData } = useRunTrials(runId);
  const { data: reportData, isError: reportMissing } = useRunReport(runId);
  const cancelRun = useCancelRun(runId);
  const sse = useRunEvents(runId, Boolean(runId));

  const [enabledTypes, setEnabledTypes] = useState<Set<string>>(() => new Set(PERSISTED_EVENT_TYPES));
  const [showCancelModal, setShowCancelModal] = useState(false);
  const [cancelReason, setCancelReason] = useState("人工中止当前研究任务");

  useEffect(() => {
    if (activeTab === "trials" && Number.isFinite(highlightTrial) && highlightTrial > 0) {
      const el = document.getElementById(`trial-row-${highlightTrial}`);
      el?.scrollIntoView({ behavior: "smooth", block: "center" });
    }
  }, [activeTab, highlightTrial, trialsData]);

  const setTab = (tab: "timeline" | "trials" | "report", extra?: Record<string, string>) => {
    const next = new URLSearchParams();
    next.set("tab", tab);
    if (extra) {
      for (const [k, v] of Object.entries(extra)) {
        if (v) next.set(k, v);
      }
    }
    setParams(next);
  };

  if (isLoading) {
    return <div className="p-8 text-center text-sm text-[var(--ink-muted)]">正在加载研究任务…</div>;
  }
  if (error || !run) {
    return <ErrorState error={error ?? new Error("未找到研究任务")} onRetry={() => void refetch()} />;
  }

  const trialPct = Math.min(100, Math.round((run.budget.trials_used / Math.max(1, run.budget.max_trials)) * 100));
  const usdPct = Math.min(100, Math.round((run.budget.llm_cost_usd / Math.max(0.01, run.budget.max_llm_usd)) * 100));
  const canCancel =
    (run.status === "queued" || run.status === "running" || run.status === "awaiting_approval") &&
    (me?.role === "admin" || me?.id === run.created_by);

  const filteredEvents = sse.events.filter((e) => enabledTypes.has(e.type));
  const trials = trialsData?.items ?? [];

  return (
    <div className="space-y-4">
      <PageHeader
        title={run.goal}
        subtitle={`${run.id} · 快照 ${run.snapshot_id} · 切分 ${run.split_id}`}
        actions={
          <>
            <StatusBadge status={run.status} labelMap={RUN_STATUS_LABEL} />
            {run.outcome && <StatusBadge status={run.outcome} labelMap={RUN_OUTCOME_LABEL} />}
            {run.status === "awaiting_approval" && (
              <Link
                to="/approvals?status=pending"
                className="rounded-lg bg-amber-500 px-3 py-1.5 text-xs font-medium text-white hover:bg-amber-600"
              >
                去审批
              </Link>
            )}
            {canCancel && (
              <button
                type="button"
                onClick={() => setShowCancelModal(true)}
                className="inline-flex items-center gap-1 rounded-lg border border-red-300 px-3 py-1.5 text-xs font-medium text-red-700 hover:bg-red-50"
              >
                <XCircle className="h-3.5 w-3.5" />
                取消任务
              </button>
            )}
          </>
        }
      />

      {/* 预算进度条与 SSE 状态 */}
      <div className="grid gap-3 rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 md:grid-cols-3">
        <div>
          <div className="flex justify-between text-xs">
            <span className="text-[var(--ink-2)]">trial 预算</span>
            <span className="font-mono tabular-nums">
              {run.budget.trials_used} / {run.budget.max_trials}
            </span>
          </div>
          <div className="mt-1.5 h-2 overflow-hidden rounded-full bg-[var(--surface-0)]">
            <div
              className={`h-full ${trialPct >= 100 ? "bg-red-500" : trialPct >= 80 ? "bg-amber-500" : "bg-sky-600"}`}
              style={{ width: `${trialPct}%` }}
            />
          </div>
        </div>
        <div>
          <div className="flex justify-between text-xs">
            <span className="text-[var(--ink-2)]">LLM 预算</span>
            <span className="font-mono tabular-nums">
              {usd(run.budget.llm_cost_usd)} / {usd(run.budget.max_llm_usd)}
            </span>
          </div>
          <div className="mt-1.5 h-2 overflow-hidden rounded-full bg-[var(--surface-0)]">
            <div
              className={`h-full ${usdPct >= 100 ? "bg-red-500" : usdPct >= 80 ? "bg-amber-500" : "bg-emerald-600"}`}
              style={{ width: `${usdPct}%` }}
            />
          </div>
        </div>
        <div className="flex items-center justify-end gap-2 text-xs">
          <span
            className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 ${
              sse.connection === "open"
                ? "border-emerald-300 bg-emerald-50 text-emerald-800"
                : sse.connection === "retrying"
                  ? "border-amber-300 bg-amber-50 text-amber-800"
                  : "border-[var(--border-1)] bg-[var(--surface-1)] text-[var(--ink-muted)]"
            }`}
          >
            <span>
              {sse.connection === "open"
                ? "● 实时已连接"
                : sse.connection === "retrying"
                  ? "◌ 重连中"
                  : sse.connection === "connecting"
                    ? "◌ 连接中"
                    : "○ 已结束"}
            </span>
          </span>
        </div>
      </div>

      {/* Tab 导航 */}
      <div role="tablist" className="flex gap-1 border-b border-[var(--border-1)]">
        {[
          { id: "timeline" as const, label: `时间线 (${sse.events.length})` },
          { id: "trials" as const, label: `Trials (${trials.length})` },
          { id: "report" as const, label: "报告" },
        ].map((t) => (
          <button
            key={t.id}
            type="button"
            role="tab"
            aria-selected={activeTab === t.id}
            onClick={() => setTab(t.id)}
            className={`border-b-2 px-4 py-2 text-sm font-medium transition-colors ${
              activeTab === t.id
                ? "border-slate-900 text-[var(--ink-1)] dark:border-sky-400"
                : "border-transparent text-[var(--ink-muted)] hover:text-[var(--ink-1)]"
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {/* Tab 1: 时间线 */}
      {activeTab === "timeline" && (
        <div className="space-y-3">
          <div className="flex flex-wrap items-center gap-2 text-xs">
            {PERSISTED_EVENT_TYPES.map((tp) => {
              const checked = enabledTypes.has(tp);
              return (
                <label
                  key={tp}
                  className="inline-flex cursor-pointer items-center gap-1 rounded-full border border-[var(--border-1)] bg-[var(--surface-2)] px-2.5 py-1"
                >
                  <input
                    type="checkbox"
                    checked={checked}
                    onChange={() => {
                      const next = new Set(enabledTypes);
                      if (checked) next.delete(tp);
                      else next.add(tp);
                      setEnabledTypes(next);
                    }}
                  />
                  <span>{tp}</span>
                </label>
              );
            })}
          </div>

          <div role="log" aria-live="polite" className="space-y-2">
            {filteredEvents.length === 0 ? (
              <EmptyState title="等待事件写入…" description="Worker 领取任务后将实时推送节点、LLM 与工具轨迹。" />
            ) : (
              filteredEvents.map((ev) => (
                <EventRow
                  key={ev.id}
                  ev={ev}
                  onJumpTrial={(tid) => setTab("trials", { trial: String(tid) })}
                />
              ))
            )}
          </div>
        </div>
      )}

      {/* Tab 2: Trials */}
      {activeTab === "trials" && (
        <div className="overflow-x-auto rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)]">
          {trials.length === 0 ? (
            <div className="p-6">
              <EmptyState title="尚未评估任何表达式" description="进入 evaluate 阶段后将在此展示每条只追加试验记录。" />
            </div>
          ) : (
            <table className="w-full text-left text-xs">
              <thead className="border-b border-[var(--border-1)] bg-[var(--surface-1)] text-[var(--ink-muted)]">
                <tr>
                  <th className="px-3 py-2">#</th>
                  <th className="px-3 py-2">窗口</th>
                  <th className="px-3 py-2">工具</th>
                  <th className="px-3 py-2">表达式</th>
                  <th className="px-3 py-2">IC</th>
                  <th className="px-3 py-2">ICIR</th>
                  <th className="px-3 py-2">t</th>
                  <th className="px-3 py-2">p</th>
                  <th className="px-3 py-2">覆盖率</th>
                  <th className="px-3 py-2">最大相关</th>
                  <th className="px-3 py-2">前视</th>
                  <th className="px-3 py-2">证据等级</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-1)]">
                {trials.map((tr) => {
                  const isHi = tr.id === highlightTrial;
                  return (
                    <tr
                      key={tr.id}
                      id={`trial-row-${tr.id}`}
                      data-highlighted={isHi ? "true" : undefined}
                    >
                      <td className="px-3 py-2 font-mono font-medium">#{tr.id}</td>
                      <td className="px-3 py-2">
                        <StatusBadge status={tr.window} />
                      </td>
                      <td className="px-3 py-2 font-mono text-[11px]">{tr.tool}</td>
                      <td className="max-w-[240px] truncate px-3 py-2 font-mono" title={tr.expr}>
                        {tr.expr}
                      </td>
                      <td className={`px-3 py-2 ${isHi && highlightField === "ic_mean" ? "font-bold underline" : ""}`}>
                        <Num value={tr.ic} kind="float" digits={4} />
                      </td>
                      <td className={`px-3 py-2 ${isHi && highlightField === "icir" ? "font-bold underline" : ""}`}>
                        <Num value={tr.icir} kind="float" digits={3} />
                      </td>
                      <td className="px-3 py-2">
                        <Num value={tr.t_stat} kind="float" digits={2} />
                      </td>
                      <td className="px-3 py-2">
                        <Num value={tr.p_value} kind="pvalue" />
                      </td>
                      <td className="px-3 py-2">
                        <Num value={tr.coverage} kind="pct" digits={1} />
                      </td>
                      <td className="px-3 py-2">
                        <Num value={tr.max_corr} kind="float" digits={2} />
                      </td>
                      <td className="px-3 py-2">
                        {tr.lookahead_ok === null ? "—" : tr.lookahead_ok ? "✓" : "⛔"}
                      </td>
                      <td className="px-3 py-2">
                        <EvidenceBadge level={tr.evidence_level} contamination={tr.contamination} />
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>
      )}

      {/* Tab 3: Report */}
      {activeTab === "report" && (
        <div className="space-y-3">
          {reportMissing || !reportData ? (
            <EmptyState
              title="报告尚未生成"
              description="研究报告将在留出集评估与回测完成后由代码渲染并核验通过后展示。"
            />
          ) : (
            <>
              {!reportData.faithfulness_passed && (
                <IntegrityBanner
                  kind="faithfulness"
                  message={`报告未通过数字忠实性核验：发现 ${reportData.faithfulness_issues.length} 个问题（不可提交审批）`}
                />
              )}
              <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-5">
                <div className="mb-4 flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-1)] pb-3">
                  <div className="flex items-center gap-2 text-xs">
                    <span className="font-semibold">研究报告</span>
                    <span
                      className={`rounded-full px-2 py-0.5 font-medium ${
                        reportData.faithfulness_passed
                          ? "bg-emerald-50 text-emerald-800"
                          : "bg-red-50 text-red-800"
                      }`}
                    >
                      faithfulness {reportData.faithfulness_passed ? "✓ 通过" : "✕ 未通过"}
                    </span>
                  </div>
                  <div className="flex items-center gap-2">
                    <CopyButton text={reportData.markdown_rendered} label="复制 Markdown" />
                    <button
                      type="button"
                      onClick={() => {
                        const blob = new Blob([reportData.markdown_rendered], { type: "text/markdown;charset=utf-8" });
                        const url = URL.createObjectURL(blob);
                        const a = document.createElement("a");
                        a.href = url;
                        a.download = `${run.id}-report.md`;
                        a.click();
                        URL.revokeObjectURL(url);
                      }}
                      className="inline-flex items-center gap-1 rounded border border-[var(--border-1)] px-2 py-1 text-xs hover:bg-[var(--surface-0)]"
                    >
                      <Download className="h-3.5 w-3.5" />
                      下载 .md
                    </button>
                  </div>
                </div>
                <Markdown
                  content={enhanceReportTraceability(
                    reportData.markdown_rendered,
                    new Set(trials.map((t) => t.id)),
                  )}
                  onTrialRef={(tid, field) =>
                    setTab("trials", { trial: String(tid), ...(field ? { field } : {}) })
                  }
                  onBacktestRef={(btId) => navigate(`/backtests/${btId}`)}
                />
              </div>
            </>
          )}
        </div>
      )}

      {/* 取消任务二次确认弹窗 */}
      {showCancelModal && (
        <div
          role="alertdialog"
          aria-modal="true"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
        >
          <div className="w-full max-w-md rounded-2xl border border-[var(--border-1)] bg-[var(--surface-2)] p-5 shadow-xl">
            <h3 className="text-base font-semibold text-red-700">确认取消研究任务？</h3>
            <p className="mt-2 text-xs text-[var(--ink-2)]">
              该 run 名下所有待处理的审批都会立即作废（system:cancel），register 审批中的候选因子将被置为 rejected 且不再恢复执行。
            </p>
            <input
              type="text"
              value={cancelReason}
              onChange={(e) => setCancelReason(e.target.value)}
              className="mt-3 w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-1.5 text-xs"
            />
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setShowCancelModal(false)}
                className="rounded-lg border border-[var(--border-1)] px-3 py-1.5 text-xs"
              >
                返回
              </button>
              <button
                type="button"
                disabled={cancelRun.isPending}
                onClick={async () => {
                  await cancelRun.mutateAsync(cancelReason);
                  setShowCancelModal(false);
                }}
                className="rounded-lg bg-red-600 px-3.5 py-1.5 text-xs font-medium text-white hover:bg-red-700"
              >
                {cancelRun.isPending ? "取消中…" : "确认取消"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
