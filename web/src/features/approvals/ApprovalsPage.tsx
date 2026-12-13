/**
 * 审批中心（frontend.md §6.4）：
 * - 左列表右详情 + j/k 键盘切换
 * - hard_fail 候选复选框禁用并展示原因；严格以服务端 viewer.can_decide / can_approve / block_reasons 为准
 * - 二次确认弹窗要求勾选污染/已知偏差确认，提交时携带 If-Match 与 Idempotency-Key
 */

import { Ban, CheckCircle2, Info, XCircle } from "lucide-react";
import { useEffect, useState } from "react";
import { Link, useSearchParams } from "react-router";
import { ProblemError } from "../../api/problem";
import { useApprovalDetail, useApprovals, useDecideApproval } from "../../api/queries";
import type { ApprovalItemOut, ApprovalOut } from "../../api/types";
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
import {
  APPROVAL_KIND_LABEL,
  APPROVAL_STATUS_LABEL,
  BLOCK_REASON_LABEL,
  HARD_FAIL_LABEL,
  labelOf,
} from "../../i18n/enums";
import { formatDateTime } from "../../lib/format";

const DSL_NAME_RE = /^[a-z][a-z0-9_]{2,40}$/;

function formatDecider(decidedBy: string | null): string {
  if (!decidedBy) return "—";
  if (decidedBy === "system:expiry") return "系统（审批过期）";
  if (decidedBy === "system:cancel") return "系统（run 已取消）";
  return decidedBy;
}

function ApprovalDetailPanel({
  apv,
  onRefresh,
}: {
  apv: ApprovalOut;
  onRefresh: () => void;
}) {
  const decide = useDecideApproval();
  const payload = apv.payload;
  const items = apv.items ?? [];
  const rawCands = Array.isArray(payload.candidates)
    ? (payload.candidates as Array<Record<string, unknown>>)
    : [];
  const candByKey = new Map<string, Record<string, unknown>>();
  for (const c of rawCands) {
    const k = String(c.candidate_key ?? String(c.canonical_hash ?? "").slice(0, 12));
    if (k) candByKey.set(k, c);
  }

  const holdoutLimit = typeof payload.holdout_limit === "number" ? payload.holdout_limit : null;
  const snapInfo = (payload.snapshot ?? {}) as Record<string, unknown>;
  const contamInfo = (payload.contamination ?? {}) as Record<string, unknown>;
  const isSynthetic = Boolean(snapInfo.is_synthetic || payload.is_synthetic);
  const needsAck =
    isSynthetic ||
    Boolean(contamInfo.label && contamInfo.label !== "none") ||
    (Array.isArray(snapInfo.known_biases) && snapInfo.known_biases.length > 0);

  const [selected, setSelected] = useState<string[]>([]);
  const [names, setNames] = useState<Record<string, string>>({});
  const [reason, setReason] = useState("");
  const [confirmMode, setConfirmMode] = useState<"approve" | "reject" | null>(null);
  const [ackChecked, setAckChecked] = useState(false);
  const [idemKey, setIdemKey] = useState("");
  const [feedback, setFeedback] = useState<{ ok: boolean; msg: string } | null>(null);

  useEffect(() => {
    setSelected([]);
    const initNames: Record<string, string> = {};
    for (const [k, c] of candByKey.entries()) {
      if (typeof c.suggested_name === "string" && c.suggested_name) {
        initNames[k] = c.suggested_name;
      }
    }
    setNames(initNames);
    setReason("");
    setConfirmMode(null);
    setAckChecked(false);
    setFeedback(null);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [apv.id]);

  const viewer = apv.viewer;
  const isPending = apv.status === "pending";
  const reasonTrim = reason.trim();
  const reasonOk = reasonTrim.length >= 10 && reasonTrim.length <= 2000;
  const selectionRequired = apv.kind === "holdout" || apv.kind === "register";
  const nameValid =
    apv.kind !== "register" ||
    selected.every((k) => {
      const n = names[k];
      return !n || DSL_NAME_RE.test(n);
    });

  const canClickReject = isPending && Boolean(viewer?.can_decide) && reasonOk;
  const canClickApprove =
    isPending &&
    Boolean(viewer?.can_approve ?? viewer?.can_decide) &&
    reasonOk &&
    (!selectionRequired || selected.length > 0) &&
    nameValid;

  const toggleSelect = (item: ApprovalItemOut) => {
    if (item.hard_fail || !isPending) return;
    setSelected((prev) => {
      if (prev.includes(item.candidate_key)) {
        return prev.filter((k) => k !== item.candidate_key);
      }
      if (apv.kind === "holdout" && holdoutLimit !== null && prev.length >= holdoutLimit) {
        return prev;
      }
      return [...prev, item.candidate_key];
    });
  };

  const openConfirm = (mode: "approve" | "reject") => {
    setAckChecked(false);
    setIdemKey(
      typeof crypto !== "undefined" && crypto.randomUUID ? crypto.randomUUID() : `apv-${Date.now()}`,
    );
    setConfirmMode(mode);
  };

  const submitDecision = async () => {
    if (!confirmMode) return;
    setFeedback(null);
    try {
      const filteredNames: Record<string, string> = {};
      if (apv.kind === "register" && confirmMode === "approve") {
        for (const k of selected) {
          if (names[k]) filteredNames[k] = names[k];
        }
      }
      await decide.mutateAsync({
        approvalId: apv.id,
        version: apv.version,
        idempotencyKey: idemKey,
        decision: confirmMode,
        reason: reasonTrim,
        selected_candidate_keys: confirmMode === "approve" ? selected : [],
        names: filteredNames,
      });
      setConfirmMode(null);
      setFeedback({
        ok: true,
        msg: confirmMode === "approve" ? "已批准，系统将继续执行后续步骤。" : "已拒绝该审批单。",
      });
    } catch (err) {
      if (err instanceof ProblemError && (err.status === 412 || err.code === "already-decided")) {
        setFeedback({ ok: false, msg: "该审批单已被他人更新或处理，已自动刷新最新状态。" });
        setConfirmMode(null);
        onRefresh();
      } else {
        setFeedback({ ok: false, msg: err instanceof Error ? err.message : "提交审批失败" });
      }
    }
  };

  return (
    <div className="space-y-4 rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-5">
      {/* 头部信息 */}
      <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--border-1)] pb-3">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-base font-semibold">{labelOf(APPROVAL_KIND_LABEL, apv.kind)}</h2>
            <StatusBadge status={apv.status} labelMap={APPROVAL_STATUS_LABEL} />
            <span className="font-mono text-xs text-[var(--ink-muted)]">v{apv.version}</span>
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-3 text-xs text-[var(--ink-2)]">
            <span className="font-mono">{apv.id}</span>
            {apv.subject.type === "run" && (
              <Link to={`/runs/${apv.subject.id}`} className="font-mono text-sky-600 hover:underline">
                {apv.subject.id}
              </Link>
            )}
            <span>过期时间：{formatDateTime(apv.expires_at)}</span>
          </div>
        </div>
        {apv.kind === "register" && apv.subject.type === "run" && (
          <Link
            to={`/runs/${apv.subject.id}?tab=report`}
            className="rounded-lg border border-[var(--border-1)] px-2.5 py-1 text-xs hover:bg-[var(--surface-0)]"
          >
            查看完整报告 →
          </Link>
        )}
      </div>

      {/* 合成数据 / 污染 / 已知偏差横幅 */}
      {isSynthetic && (
        <IntegrityBanner
          kind="synthetic"
          message="当前数据快照为合成数据，结果仅供演示，不能上线（spec §8.6）"
        />
      )}
      {typeof contamInfo.notice === "string" && contamInfo.notice && (
        <IntegrityBanner
          kind="contamination"
          message={contamInfo.notice}
          details={
            typeof contamInfo.max_knowledge_cutoff === "string"
              ? `模型知识截止日：${contamInfo.max_knowledge_cutoff}`
              : undefined
          }
        />
      )}

      {/* 已决审批摘要 */}
      {!isPending && (
        <div className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] p-3 text-xs">
          <div className="flex flex-wrap items-center gap-3">
            <span className="font-semibold">
              决策结果：{labelOf(APPROVAL_STATUS_LABEL, apv.status)}
            </span>
            <span>决策人：{formatDecider(apv.decided_by)}</span>
            <span>时间：{formatDateTime(apv.decided_at)}</span>
            {apv.self_approved && (
              <span className="rounded bg-amber-100 px-1.5 py-0.5 text-[11px] text-amber-900">
                self_approved
              </span>
            )}
          </div>
          {apv.reason && (
            <div className="mt-1.5 text-[var(--ink-2)]">
              理由：{apv.reason === "run_cancelled" ? "run 已取消，审批自动作废" : apv.reason}
            </div>
          )}
        </div>
      )}

      {/* 候选卡片列表 */}
      {items.length > 0 && (
        <div className="space-y-2">
          <div className="flex items-center justify-between text-xs text-[var(--ink-2)]">
            <span>候选清单（共 {items.length} 个）</span>
            {apv.kind === "holdout" && holdoutLimit !== null && isPending && (
              <span className="tabular-nums">
                已选 {selected.length} / {holdoutLimit}（holdout 上限）
              </span>
            )}
          </div>

          <div className="grid gap-3 md:grid-cols-2">
            {items.map((item) => {
              const card = candByKey.get(item.candidate_key) ?? {};
              const expr = String(card.expr ?? "");
              const isChecked = selected.includes(item.candidate_key);
              const limitReached =
                apv.kind === "holdout" &&
                holdoutLimit !== null &&
                !isChecked &&
                selected.length >= holdoutLimit;
              const isMetrics = (card.is_metrics ?? {}) as Record<string, unknown>;
              const hyp = (card.hypothesis ?? {}) as Record<string, unknown>;
              const maxCorr = (card.max_corr ?? {}) as Record<string, unknown>;

              return (
                <div
                  key={item.candidate_key}
                  data-testid={`candidate-card-${item.candidate_key}`}
                  className={`rounded-xl border p-3.5 text-xs ${
                    item.hard_fail
                      ? "border-red-300 bg-red-50/40 opacity-85"
                      : isChecked
                        ? "border-sky-500 bg-sky-50/30"
                        : "border-[var(--border-1)] bg-[var(--surface-1)]"
                  }`}
                >
                  <div className="flex items-start justify-between gap-2">
                    <label className="flex cursor-pointer items-center gap-2 font-medium">
                      {isPending && (
                        <input
                          type="checkbox"
                          aria-label={`选择候选 #${item.trial_id ?? item.item_no}`}
                          checked={isChecked}
                          disabled={item.hard_fail || limitReached}
                          onChange={() => toggleSelect(item)}
                        />
                      )}
                      <span>
                        候选 #{item.trial_id ?? item.item_no} ·{" "}
                        <span className="font-mono text-[var(--ink-muted)]">{item.candidate_key}</span>
                      </span>
                    </label>
                    {item.hard_fail ? (
                      <span className="inline-flex items-center gap-1 rounded bg-red-100 px-1.5 py-0.5 text-[11px] font-semibold text-red-800">
                        <Ban className="h-3 w-3" /> 硬性否决
                      </span>
                    ) : !isPending ? (
                      <span className="rounded bg-[var(--surface-0)] px-1.5 py-0.5 text-[11px]">
                        {item.selected === true ? "✓ 已批准" : "未选中"}
                      </span>
                    ) : (
                      <EvidenceBadge level={apv.kind === "register" ? "PSEUDO_OOS" : "IS"} />
                    )}
                  </div>

                  {expr && (
                    <div className="mt-2 flex items-center justify-between gap-2 rounded bg-[var(--surface-0)] px-2 py-1.5 font-mono text-[11px]">
                      <span className="truncate" title={expr}>
                        {expr}
                      </span>
                      <CopyButton text={expr} label="复制" />
                    </div>
                  )}

                  {typeof hyp.statement === "string" && hyp.statement && (
                    <div className="mt-2 text-[var(--ink-2)]">{hyp.statement}</div>
                  )}

                  <div className="mt-2 grid grid-cols-3 gap-1.5 text-[11px] text-[var(--ink-2)]">
                    <div>
                      IC: <Num value={typeof isMetrics.ic_mean === "number" ? isMetrics.ic_mean : null} digits={4} />
                    </div>
                    <div>
                      ICIR: <Num value={typeof isMetrics.icir === "number" ? isMetrics.icir : null} digits={3} />
                    </div>
                    <div>
                      t: <Num value={typeof isMetrics.t === "number" ? isMetrics.t : null} digits={2} />
                    </div>
                    <div>
                      Holm p: <Num value={typeof card.p_holm === "number" ? card.p_holm : null} kind="pvalue" />
                    </div>
                    <div>
                      DSR: <Num value={typeof card.dsr === "number" ? card.dsr : null} digits={3} />
                    </div>
                    <div>
                      相关: <Num value={typeof maxCorr.value === "number" ? maxCorr.value : null} digits={2} />
                    </div>
                  </div>

                  {item.hard_fail && item.hard_fail_reasons.length > 0 && (
                    <ul className="mt-2 space-y-0.5 text-[11px] text-red-700">
                      {item.hard_fail_reasons.map((code) => (
                        <li key={code}>⛔ {labelOf(HARD_FAIL_LABEL, code)}</li>
                      ))}
                    </ul>
                  )}

                  {apv.kind === "register" && isPending && !item.hard_fail && (
                    <div className="mt-2.5">
                      <label className="mb-1 block text-[11px] text-[var(--ink-2)]">入库因子名</label>
                      <input
                        type="text"
                        value={names[item.candidate_key] ?? ""}
                        onChange={(e) =>
                          setNames((prev) => ({ ...prev, [item.candidate_key]: e.target.value }))
                        }
                        className="w-full rounded border border-[var(--border-1)] bg-[var(--surface-2)] px-2 py-1 font-mono text-xs"
                      />
                      {names[item.candidate_key] && !DSL_NAME_RE.test(names[item.candidate_key] ?? "") && (
                        <div className="mt-0.5 text-[11px] text-red-600">
                          因子名须匹配 ^[a-z][a-z0-9_]{"{2,40}"}$
                        </div>
                      )}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </div>
      )}

      {/* 决策表单区（仅 pending 展示） */}
      {isPending && (
        <div className="space-y-3 border-t border-[var(--border-1)] pt-4">
          <div>
            <div className="mb-1 flex items-center justify-between text-xs">
              <label htmlFor="approval-reason" className="font-medium text-[var(--ink-2)]">
                审批理由 *（至少 10 字）
              </label>
              <span className="tabular-nums text-[var(--ink-muted)]">{reasonTrim.length} / 2000</span>
            </div>
            <textarea
              id="approval-reason"
              rows={3}
              value={reason}
              onChange={(e) => setReason(e.target.value)}
              placeholder="请写明经济学逻辑、多重检验表现与风险考量…"
              className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] p-2.5 text-xs"
            />
          </div>

          {viewer?.is_self && viewer.can_self_approve && (
            <div className="flex items-center gap-1.5 text-xs text-amber-800">
              <Info className="h-3.5 w-3.5" />
              <span>你是该请求的发起人，此次审批将在审计日志中标记为 self_approved。</span>
            </div>
          )}

          {viewer && viewer.block_reasons.length > 0 && (
            <div className="space-y-1 rounded-lg border border-amber-200 bg-amber-50 p-2.5 text-xs text-amber-900">
              {viewer.block_reasons.map((br) => (
                <div key={br}>• {labelOf(BLOCK_REASON_LABEL, br)}</div>
              ))}
            </div>
          )}

          <div className="flex flex-wrap justify-end gap-2">
            <button
              type="button"
              disabled={!canClickReject}
              onClick={() => openConfirm("reject")}
              className="inline-flex items-center gap-1 rounded-lg border border-red-300 px-3.5 py-2 text-xs font-medium text-red-700 hover:bg-red-50 disabled:cursor-not-allowed disabled:opacity-40"
            >
              <XCircle className="h-3.5 w-3.5" />
              拒绝
            </button>
            <button
              type="button"
              disabled={!canClickApprove}
              onClick={() => openConfirm("approve")}
              className="inline-flex items-center gap-1 rounded-lg bg-slate-900 px-4 py-2 text-xs font-medium text-white hover:bg-slate-800 disabled:cursor-not-allowed disabled:opacity-40 dark:bg-sky-600"
            >
              <CheckCircle2 className="h-3.5 w-3.5" />
              {apv.kind === "holdout"
                ? `批准查看 holdout (${selected.length})`
                : apv.kind === "register"
                  ? `批准入库 (${selected.length})`
                  : "批准"}
            </button>
          </div>
        </div>
      )}

      {feedback && (
        <div
          role="status"
          className={`rounded-lg border px-3 py-2 text-xs ${
            feedback.ok
              ? "border-emerald-300 bg-emerald-50 text-emerald-900"
              : "border-red-300 bg-red-50 text-red-900"
          }`}
        >
          {feedback.msg}
        </div>
      )}

      {/* 二次确认对话框 */}
      {confirmMode && (
        <div
          role="alertdialog"
          aria-modal="true"
          aria-label="确认审批决策"
          className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
        >
          <div className="w-full max-w-md rounded-2xl border border-[var(--border-1)] bg-[var(--surface-2)] p-5 shadow-xl">
            <h3 className="text-base font-semibold">
              {confirmMode === "approve"
                ? `确认批准：${labelOf(APPROVAL_KIND_LABEL, apv.kind)}`
                : `确认拒绝：${labelOf(APPROVAL_KIND_LABEL, apv.kind)}`}
            </h3>
            <p className="mt-2 text-xs text-[var(--ink-2)]">
              {confirmMode === "approve" && apv.kind === "holdout"
                ? `将对所选 ${selected.length} 个候选各执行一次留出集检验，且同一表达式在同一窗口只能使用一次。`
                : confirmMode === "approve" && apv.kind === "register"
                  ? `将把选中的 ${selected.length} 个候选登记为 approved；未选中的候选将进入终态 rejected。`
                  : "拒绝后审批单进入终态，相关候选将被拒绝。"}
            </p>
            <div className="mt-3 rounded-lg bg-[var(--surface-1)] p-2.5 text-xs text-[var(--ink-2)]">
              理由：{reasonTrim}
            </div>
            {confirmMode === "approve" && needsAck && (
              <label className="mt-3 flex cursor-pointer items-start gap-2 text-xs font-medium text-amber-900">
                <input
                  type="checkbox"
                  checked={ackChecked}
                  onChange={(e) => setAckChecked(e.target.checked)}
                />
                <span>我已阅读污染警告、合成数据提示与已知偏差</span>
              </label>
            )}
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                disabled={decide.isPending}
                onClick={() => setConfirmMode(null)}
                className="rounded-lg border border-[var(--border-1)] px-3 py-1.5 text-xs"
              >
                返回修改
              </button>
              <button
                type="button"
                disabled={decide.isPending || (confirmMode === "approve" && needsAck && !ackChecked)}
                onClick={() => void submitDecision()}
                className={`rounded-lg px-4 py-1.5 text-xs font-medium text-white disabled:opacity-40 ${
                  confirmMode === "approve" ? "bg-slate-900 dark:bg-sky-600" : "bg-red-600"
                }`}
              >
                {decide.isPending ? "提交中…" : confirmMode === "approve" ? "确认批准" : "确认拒绝"}
              </button>
            </div>
          </div>
        </div>
      )}
    </div>
  );
}

export function ApprovalsPage() {
  const [params, setParams] = useSearchParams();
  const status = params.get("status") ?? "pending";
  const kind = params.get("kind") ?? "";
  const selectedId = params.get("id");

  const { data: listData, isLoading, error, refetch } = useApprovals({
    status: status === "all" ? undefined : status,
    kind: kind || undefined,
    limit: 50,
  });

  const items = listData?.items ?? [];
  const activeId = selectedId || items[0]?.id || null;
  const { data: detail, refetch: refetchDetail } = useApprovalDetail(activeId);

  // j / k 键盘切换审批单（不设一键批准快捷键，防误操作）
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (
        e.target instanceof HTMLInputElement ||
        e.target instanceof HTMLTextAreaElement ||
        e.target instanceof HTMLSelectElement
      ) {
        return;
      }
      if (items.length === 0) return;
      const curIdx = items.findIndex((x) => x.id === activeId);
      if (e.key === "j") {
        const nextItem = items[Math.min(items.length - 1, curIdx + 1)];
        if (nextItem) {
          const next = new URLSearchParams(params);
          next.set("id", nextItem.id);
          setParams(next);
        }
      } else if (e.key === "k") {
        const prevItem = items[Math.max(0, curIdx - 1)];
        if (prevItem) {
          const next = new URLSearchParams(params);
          next.set("id", prevItem.id);
          setParams(next);
        }
      }
    };
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [items, activeId, params, setParams]);

  return (
    <div className="space-y-4">
      <PageHeader
        title="审批中心"
        subtitle="所有留出集查看、因子入库、上线下线与关键运维动作的唯一人工把关入口"
      />

      {/* 状态与类型筛选 */}
      <div className="flex flex-wrap items-center gap-2">
        {(["pending", "approved", "rejected", "expired"] as const).map((st) => (
          <button
            key={st}
            type="button"
            onClick={() => {
              const next = new URLSearchParams(params);
              next.set("status", st);
              next.delete("id");
              setParams(next);
            }}
            className={`rounded-lg px-3 py-1.5 text-xs font-medium ${
              status === st
                ? "bg-slate-900 text-white dark:bg-sky-600"
                : "border border-[var(--border-1)] bg-[var(--surface-2)] text-[var(--ink-2)]"
            }`}
          >
            {labelOf(APPROVAL_STATUS_LABEL, st)}
          </button>
        ))}

        <select
          aria-label="审批类型筛选"
          value={kind}
          onChange={(e) => {
            const next = new URLSearchParams(params);
            if (e.target.value) next.set("kind", e.target.value);
            else next.delete("kind");
            next.delete("id");
            setParams(next);
          }}
          className="ml-auto rounded-lg border border-[var(--border-1)] bg-[var(--surface-2)] px-3 py-1.5 text-xs"
        >
          <option value="">全部类型</option>
          {Object.entries(APPROVAL_KIND_LABEL).map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>
      </div>

      {error && <ErrorState error={error} onRetry={() => void refetch()} />}

      {isLoading ? (
        <div className="p-8 text-center text-xs text-[var(--ink-muted)]">正在加载审批队列…</div>
      ) : items.length === 0 ? (
        <EmptyState title="没有匹配的审批单" description="待处理审批清空后，系统会在新任务到达审批节点时自动提醒。" />
      ) : (
        <div className="grid gap-4 lg:grid-cols-12">
          <div className="space-y-2 lg:col-span-4">
            {items.map((apv) => {
              const isSel = apv.id === activeId;
              return (
                <button
                  key={apv.id}
                  type="button"
                  onClick={() => {
                    const next = new URLSearchParams(params);
                    next.set("id", apv.id);
                    setParams(next);
                  }}
                  className={`block w-full rounded-xl border p-3 text-left text-xs transition-colors ${
                    isSel
                      ? "border-slate-900 bg-[var(--surface-2)] shadow-xs dark:border-sky-400"
                      : "border-[var(--border-1)] bg-[var(--surface-1)] hover:bg-[var(--surface-2)]"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold">{labelOf(APPROVAL_KIND_LABEL, apv.kind)}</span>
                    <StatusBadge status={apv.status} labelMap={APPROVAL_STATUS_LABEL} />
                  </div>
                  <div className="mt-1 font-mono text-[11px] text-[var(--ink-muted)]">
                    {apv.subject.type}:{apv.subject.id.slice(0, 16)}
                  </div>
                  <div className="mt-1 text-[11px] text-[var(--ink-muted)]">
                    发起时间：{formatDateTime(apv.requested_at)}
                  </div>
                </button>
              );
            })}
          </div>

          <div className="lg:col-span-8">
            {detail ? (
              <ApprovalDetailPanel
                apv={detail}
                onRefresh={() => {
                  void refetch();
                  void refetchDetail();
                }}
              />
            ) : (
              <EmptyState title="请选择左侧审批单查看详情" />
            )}
          </div>
        </div>
      )}
    </div>
  );
}
