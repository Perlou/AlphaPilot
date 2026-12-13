/**
 * 因子库看板（5+1 列，无拖拽，合成数据禁止发起上线）与因子详情页（来源链路 LineageFlow + 生命周期事件；frontend.md §6.5）。
 */

import { ArrowRight } from "lucide-react";
import { useState } from "react";
import { Link, useParams } from "react-router";
import { useFactorAction, useFactorDetail, useFactors } from "../../api/queries";
import type { FactorOut } from "../../api/types";
import {
  EmptyState,
  ErrorState,
  EvidenceBadge,
  IntegrityBanner,
  PageHeader,
  StatusBadge,
} from "../../components/common/Common";
import { FACTOR_STATUS_LABEL, labelOf } from "../../i18n/enums";
import { formatDateTime } from "../../lib/format";

const BOARD_COLS = ["draft", "candidate", "approved", "production", "retired"] as const;

function PromoteRetireModal({
  factor,
  action,
  onClose,
}: {
  factor: FactorOut;
  action: "promote" | "retire";
  onClose: () => void;
}) {
  const mut = useFactorAction();
  const [rationale, setRationale] = useState("");
  const [err, setErr] = useState<string | null>(null);
  const [idemKey] = useState(() =>
    typeof crypto !== "undefined" && crypto.randomUUID ? crypto.randomUUID() : `fac-${Date.now()}`,
  );

  const onSubmit = async () => {
    setErr(null);
    if (rationale.trim().length < 5) {
      setErr("请填写至少 5 个字的理由");
      return;
    }
    try {
      await mut.mutateAsync({ factorId: factor.id, action, rationale: rationale.trim(), idempotencyKey: idemKey });
      onClose();
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "提交审批失败");
    }
  };

  return (
    <div role="dialog" aria-modal="true" className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
      <div className="w-full max-w-md rounded-2xl border border-[var(--border-1)] bg-[var(--surface-2)] p-5 shadow-xl">
        <h3 className="text-base font-semibold">
          {action === "promote" ? `发起上线审批：${factor.name}` : `发起下线审批：${factor.name}`}
        </h3>
        <p className="mt-1 text-xs text-[var(--ink-2)]">
          状态变更不会立即生效，将创建一条待审批记录并在审批中心由审批人把关。
        </p>
        <textarea
          rows={3}
          value={rationale}
          onChange={(e) => setRationale(e.target.value)}
          placeholder="填写上线/下线理由…"
          className="mt-3 w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] p-2.5 text-xs"
        />
        {err && <div className="mt-2 text-xs text-red-600">{err}</div>}
        <div className="mt-4 flex justify-end gap-2">
          <button
            type="button"
            onClick={onClose}
            className="rounded-lg border border-[var(--border-1)] px-3 py-1.5 text-xs"
          >
            取消
          </button>
          <button
            type="button"
            disabled={mut.isPending}
            onClick={() => void onSubmit()}
            className="rounded-lg bg-slate-900 px-3.5 py-1.5 text-xs font-medium text-white dark:bg-sky-600"
          >
            {mut.isPending ? "提交中…" : "提交审批"}
          </button>
        </div>
      </div>
    </div>
  );
}

export function FactorsBoardPage() {
  const { data, isLoading, error, refetch } = useFactors();
  const [search, setSearch] = useState("");
  const [showRejected, setShowRejected] = useState(false);
  const [modal, setModal] = useState<{ factor: FactorOut; action: "promote" | "retire" } | null>(null);

  const all = (data?.items ?? []).filter((f) => {
    const q = search.trim().toLowerCase();
    if (!q) return true;
    return f.name.toLowerCase().includes(q) || (f.expr ?? "").toLowerCase().includes(q);
  });

  const rejected = all.filter((f) => f.status === "rejected");

  return (
    <div className="space-y-4">
      <PageHeader
        title="因子库看板"
        subtitle="所有状态迁移必须通过审批中心完成（不支持拖拽修改状态）"
        actions={
          <div className="flex items-center gap-2">
            <input
              type="search"
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              placeholder="搜索因子名或 DSL…"
              className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-2)] px-3 py-1.5 text-xs"
            />
            <button
              type="button"
              onClick={() => setShowRejected((v) => !v)}
              className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-2)] px-2.5 py-1.5 text-xs"
            >
              {showRejected ? "隐藏已拒绝" : `已拒绝 (${rejected.length})`}
            </button>
          </div>
        }
      />

      {error && <ErrorState error={error} onRetry={() => void refetch()} />}

      {isLoading ? (
        <div className="p-8 text-center text-xs text-[var(--ink-muted)]">正在加载因子库…</div>
      ) : (
        <div className="grid gap-3 md:grid-cols-3 xl:grid-cols-5">
          {BOARD_COLS.map((col) => {
            const list = all.filter((f) => f.status === col);
            return (
              <div
                key={col}
                className="flex flex-col rounded-xl border border-[var(--border-1)] bg-[var(--surface-1)] p-3"
              >
                <div className="mb-2.5 flex items-center justify-between text-xs font-semibold">
                  <span>{labelOf(FACTOR_STATUS_LABEL, col)}</span>
                  <span className="rounded-full bg-[var(--surface-0)] px-2 py-0.5 tabular-nums">{list.length}</span>
                </div>
                <div className="space-y-2">
                  {list.length === 0 ? (
                    <div className="py-6 text-center text-xs text-[var(--ink-muted)]">暂无</div>
                  ) : (
                    list.map((f) => (
                      <div
                        key={f.id}
                        className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-2)] p-2.5 text-xs"
                      >
                        <div className="flex items-center justify-between gap-1">
                          <Link to={`/factors/${f.id}`} className="font-mono font-semibold text-sky-600 hover:underline">
                            {f.name}
                          </Link>
                          <EvidenceBadge
                            level={
                              f.status === "production"
                                ? "TRUE_OOS"
                                : f.status === "approved"
                                  ? "PSEUDO_OOS"
                                  : "IS"
                            }
                          />
                        </div>
                        {f.expr && (
                          <div className="mt-1 truncate font-mono text-[11px] text-[var(--ink-2)]" title={f.expr}>
                            {f.expr}
                          </div>
                        )}
                        {f.is_synthetic && (
                          <span className="mt-1 inline-block rounded bg-red-100 px-1.5 py-0.5 text-[10px] font-medium text-red-800">
                            合成数据
                          </span>
                        )}
                        <div className="mt-2 flex flex-wrap gap-1.5">
                          {f.status === "approved" && (
                            <button
                              type="button"
                              disabled={f.is_synthetic}
                              title={f.is_synthetic ? "合成数据不能上线（spec §8.6）" : "发起上线审批"}
                              onClick={() => setModal({ factor: f, action: "promote" })}
                              className="rounded bg-slate-900 px-2 py-1 text-[11px] text-white disabled:cursor-not-allowed disabled:opacity-40 dark:bg-sky-600"
                            >
                              发起上线
                            </button>
                          )}
                          {(f.status === "approved" || f.status === "production") && (
                            <button
                              type="button"
                              onClick={() => setModal({ factor: f, action: "retire" })}
                              className="rounded border border-[var(--border-1)] px-2 py-1 text-[11px] hover:bg-[var(--surface-0)]"
                            >
                              发起下线
                            </button>
                          )}
                        </div>
                      </div>
                    ))
                  )}
                </div>
              </div>
            );
          })}
        </div>
      )}

      {showRejected && (
        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
          <h3 className="mb-2 text-xs font-semibold text-[var(--ink-2)]">已拒绝因子（终态只读）</h3>
          {rejected.length === 0 ? (
            <p className="text-xs text-[var(--ink-muted)]">暂无已拒绝因子。</p>
          ) : (
            <div className="grid gap-2 md:grid-cols-3">
              {rejected.map((f) => (
                <Link
                  key={f.id}
                  to={`/factors/${f.id}`}
                  className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] p-2.5 text-xs hover:border-sky-400"
                >
                  <div className="font-mono font-medium">{f.name}</div>
                  <div className="mt-0.5 truncate font-mono text-[11px] text-[var(--ink-muted)]">{f.expr}</div>
                </Link>
              ))}
            </div>
          )}
        </div>
      )}

      {modal && <PromoteRetireModal factor={modal.factor} action={modal.action} onClose={() => setModal(null)} />}
    </div>
  );
}

export function FactorDetailPage() {
  const { factorId = "" } = useParams();
  const idNum = Number(factorId);
  const { data: factor, isLoading, error, refetch } = useFactorDetail(idNum);
  const [modal, setModal] = useState<"promote" | "retire" | null>(null);

  if (isLoading) return <div className="p-8 text-center text-xs text-[var(--ink-muted)]">正在加载因子详情…</div>;
  if (error || !factor) return <ErrorState error={error ?? new Error("未找到因子")} onRetry={() => void refetch()} />;

  return (
    <div className="space-y-4">
      <PageHeader
        title={factor.name}
        subtitle={`${factor.kind} · ${factor.description || "无描述"}`}
        actions={
          <>
            <StatusBadge status={factor.status} labelMap={FACTOR_STATUS_LABEL} />
            {factor.status === "approved" && (
              <button
                type="button"
                disabled={factor.is_synthetic}
                title={factor.is_synthetic ? "合成数据不能上线（spec §8.6）" : undefined}
                onClick={() => setModal("promote")}
                className="rounded-lg bg-slate-900 px-3 py-1.5 text-xs text-white disabled:opacity-40 dark:bg-sky-600"
              >
                发起上线
              </button>
            )}
          </>
        }
      />

      {factor.is_synthetic && (
        <IntegrityBanner
          kind="synthetic"
          message="该因子来自合成数据快照，仅供研究演示，禁止上线生产（spec §8.6）"
        />
      )}

      {factor.expr && (
        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 text-xs">
          <div className="text-[var(--ink-muted)]">DSL 表达式</div>
          <div className="mt-1 font-mono text-sm font-medium">{factor.expr}</div>
          {factor.canonical_hash && (
            <div className="mt-1 font-mono text-[11px] text-[var(--ink-muted)]">
              canonical_hash: {factor.canonical_hash}
            </div>
          )}
        </div>
      )}

      {/* 来源链路 LineageFlow */}
      <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
        <h2 className="mb-3 text-sm font-semibold">来源溯源链路</h2>
        <div className="flex flex-wrap items-center gap-2 text-xs">
          <div className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-2">
            <div className="text-[11px] text-[var(--ink-muted)]">研究任务</div>
            {factor.origin_run_id ? (
              <Link to={`/runs/${factor.origin_run_id}`} className="font-mono text-sky-600 hover:underline">
                {factor.origin_run_id.slice(0, 14)}…
              </Link>
            ) : (
              <span className="text-[var(--ink-muted)]">无记录</span>
            )}
          </div>
          <ArrowRight className="h-4 w-4 text-[var(--ink-muted)]" />
          <div className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-2">
            <div className="text-[11px] text-[var(--ink-muted)]">样本内 Trial</div>
            {factor.origin_trial_id && factor.origin_run_id ? (
              <Link
                to={`/runs/${factor.origin_run_id}?tab=trials&trial=${factor.origin_trial_id}`}
                className="font-mono text-sky-600 hover:underline"
              >
                trial #{factor.origin_trial_id}
              </Link>
            ) : (
              <span className="text-[var(--ink-muted)]">无记录</span>
            )}
          </div>
          <ArrowRight className="h-4 w-4 text-[var(--ink-muted)]" />
          <div className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-2">
            <div className="text-[11px] text-[var(--ink-muted)]">留出集 Trial</div>
            {factor.holdout_trial_id && factor.origin_run_id ? (
              <Link
                to={`/runs/${factor.origin_run_id}?tab=trials&trial=${factor.holdout_trial_id}`}
                className="font-mono text-sky-600 hover:underline"
              >
                trial #{factor.holdout_trial_id}
              </Link>
            ) : (
              <span className="text-[var(--ink-muted)]">无记录</span>
            )}
          </div>
          <ArrowRight className="h-4 w-4 text-[var(--ink-muted)]" />
          <div className="rounded-lg border border-sky-400 bg-sky-50/40 px-3 py-2">
            <div className="text-[11px] text-[var(--ink-muted)]">当前因子</div>
            <div className="font-mono font-semibold">{factor.name}</div>
          </div>
        </div>
      </div>

      {/* 生命周期事件 */}
      <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
        <h2 className="mb-3 text-sm font-semibold">生命周期审计事件</h2>
        {(factor.events?.length ?? 0) === 0 ? (
          <EmptyState title="暂无生命周期事件" />
        ) : (
          <ul className="space-y-2 text-xs">
            {factor.events?.map((e) => (
              <li
                key={e.id}
                className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-2"
              >
                <div className="flex items-center gap-2">
                  <span className="font-mono font-medium">{e.event}</span>
                  <span className="text-[var(--ink-2)]">
                    {e.from_status ?? "∅"} → {e.to_status}
                  </span>
                  {e.approval_id && (
                    <Link to={`/approvals?id=${e.approval_id}`} className="font-mono text-sky-600 hover:underline">
                      {e.approval_id}
                    </Link>
                  )}
                </div>
                <span className="text-[11px] text-[var(--ink-muted)]">
                  {e.actor} · {formatDateTime(e.created_at)}
                </span>
              </li>
            ))}
          </ul>
        )}
      </div>

      {modal && <PromoteRetireModal factor={factor} action={modal} onClose={() => setModal(null)} />}
    </div>
  );
}
