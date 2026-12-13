/**
 * 研究任务列表页与新建研究弹窗（frontend.md §6.2）。
 */

import { Plus, X } from "lucide-react";
import { useState, type FormEvent } from "react";
import { Link, useNavigate, useSearchParams } from "react-router";
import { useCreateRun, useLLMRouting, useRuns, useSnapshots } from "../../api/queries";
import {
  EmptyState,
  ErrorState,
  IntegrityBanner,
  Num,
  PageHeader,
  StatusBadge,
} from "../../components/common/Common";
import { RUN_OUTCOME_LABEL, RUN_STATUS_LABEL, labelOf } from "../../i18n/enums";
import { formatDateTime } from "../../lib/format";

function NewRunDialog({ onClose }: { onClose: () => void }) {
  const navigate = useNavigate();
  const { data: snapData } = useSnapshots();
  const { data: routing } = useLLMRouting();
  const createRun = useCreateRun();

  const [idemKey] = useState(() =>
    typeof crypto !== "undefined" && crypto.randomUUID ? crypto.randomUUID() : `run-${Date.now()}`,
  );
  const [goal, setGoal] = useState("");
  const [maxTrials, setMaxTrials] = useState(14);
  const [maxLlmUsd, setMaxLlmUsd] = useState(2.0);
  const [holdoutLimit, setHoldoutLimit] = useState(2);
  const [horizon, setHorizon] = useState(5);
  const [sampleEvery, setSampleEvery] = useState(5);
  const [snapshotId, setSnapshotId] = useState("");
  const [splitId, setSplitId] = useState("");
  const [modelOverride, setModelOverride] = useState("");
  const [err, setErr] = useState<string | null>(null);

  const snapshots = snapData?.snapshots ?? [];
  const splits = snapData?.splits ?? [];
  const selectedSnap = snapshots.find((s) => s.id === snapshotId) ?? snapshots[0];

  const onSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setErr(null);
    const cleanGoal = goal.trim();
    if (cleanGoal.length < 4 || cleanGoal.length > 500) {
      setErr("研究目标长度必须在 4 到 500 个字符之间");
      return;
    }
    try {
      const created = await createRun.mutateAsync({
        body: {
          goal: cleanGoal,
          snapshot_id: snapshotId || undefined,
          split_id: splitId || undefined,
          max_trials: maxTrials,
          max_llm_usd: maxLlmUsd,
          horizon,
          sample_every: sampleEvery,
          holdout_limit: holdoutLimit,
          llm_overrides: modelOverride ? { "*": modelOverride } : {},
        },
        idempotencyKey: idemKey,
      });
      navigate(`/runs/${created.id}`);
    } catch (ex) {
      setErr(ex instanceof Error ? ex.message : "创建研究任务失败");
    }
  };

  return (
    <div
      role="dialog"
      aria-modal="true"
      aria-label="新建研究任务"
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4"
    >
      <div className="w-full max-w-lg rounded-2xl border border-[var(--border-1)] bg-[var(--surface-2)] p-5 shadow-xl">
        <div className="mb-4 flex items-center justify-between">
          <h2 className="text-base font-semibold">新建研究任务</h2>
          <button
            type="button"
            aria-label="关闭弹窗"
            onClick={onClose}
            className="rounded p-1 text-[var(--ink-muted)] hover:bg-[var(--surface-0)]"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        <form onSubmit={onSubmit} className="space-y-3.5 text-sm">
          <div>
            <label htmlFor="new-run-goal" className="mb-1 block text-xs font-medium text-[var(--ink-2)]">
              研究目标 *
            </label>
            <input
              id="new-run-goal"
              type="text"
              required
              value={goal}
              onChange={(e) => setGoal(e.target.value)}
              placeholder="例如：低波动+动量反转因子探索"
              className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-2 text-sm"
            />
          </div>

          <div className="grid grid-cols-3 gap-3">
            <div>
              <label htmlFor="new-run-trials" className="mb-1 block text-xs text-[var(--ink-2)]">
                trial 预算
              </label>
              <input
                id="new-run-trials"
                type="number"
                min={1}
                max={200}
                value={maxTrials}
                onChange={(e) => setMaxTrials(Number(e.target.value))}
                className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5 text-sm tabular-nums"
              />
            </div>
            <div>
              <label htmlFor="new-run-usd" className="mb-1 block text-xs text-[var(--ink-2)]">
                LLM 预算 ($)
              </label>
              <input
                id="new-run-usd"
                type="number"
                step="0.1"
                min={0.1}
                max={100}
                value={maxLlmUsd}
                onChange={(e) => setMaxLlmUsd(Number(e.target.value))}
                className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5 text-sm tabular-nums"
              />
            </div>
            <div>
              <label htmlFor="new-run-ho" className="mb-1 block text-xs text-[var(--ink-2)]">
                holdout 上限
              </label>
              <input
                id="new-run-ho"
                type="number"
                min={1}
                max={10}
                value={holdoutLimit}
                onChange={(e) => setHoldoutLimit(Number(e.target.value))}
                className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5 text-sm tabular-nums"
              />
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label htmlFor="new-run-horizon" className="mb-1 block text-xs text-[var(--ink-2)]">
                horizon（交易日）
              </label>
              <input
                id="new-run-horizon"
                type="number"
                min={1}
                max={60}
                value={horizon}
                onChange={(e) => setHorizon(Number(e.target.value))}
                className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5 text-sm tabular-nums"
              />
            </div>
            <div>
              <label htmlFor="new-run-sample" className="mb-1 block text-xs text-[var(--ink-2)]">
                sample_every（IC 采样间隔）
              </label>
              <input
                id="new-run-sample"
                type="number"
                min={1}
                max={60}
                value={sampleEvery}
                onChange={(e) => setSampleEvery(Number(e.target.value))}
                className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5 text-sm tabular-nums"
              />
            </div>
          </div>

          <div className="grid grid-cols-2 gap-3">
            <div>
              <label htmlFor="new-run-snap" className="mb-1 block text-xs text-[var(--ink-2)]">
                数据快照
              </label>
              <select
                id="new-run-snap"
                value={snapshotId}
                onChange={(e) => setSnapshotId(e.target.value)}
                className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5 text-xs"
              >
                <option value="">默认最新快照</option>
                {snapshots.map((s) => (
                  <option key={s.id} value={s.id}>
                    {s.id.slice(0, 14)} ({s.date_min}~{s.date_max}){s.is_synthetic ? " [合成]" : ""}
                  </option>
                ))}
              </select>
            </div>
            <div>
              <label htmlFor="new-run-split" className="mb-1 block text-xs text-[var(--ink-2)]">
                切分版本
              </label>
              <select
                id="new-run-split"
                value={splitId}
                onChange={(e) => setSplitId(e.target.value)}
                className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5 text-xs"
              >
                <option value="">默认切分版本</option>
                {splits.map((sp) => (
                  <option key={sp.id} value={sp.id}>
                    {sp.id} (IS→{sp.is_end})
                  </option>
                ))}
              </select>
            </div>
          </div>

          <div>
            <label htmlFor="new-run-model" className="mb-1 block text-xs text-[var(--ink-2)]">
              模型覆写（可选，仅限路由白名单）
            </label>
            <select
              id="new-run-model"
              value={modelOverride}
              onChange={(e) => setModelOverride(e.target.value)}
              className="w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5 text-xs"
            >
              <option value="">使用默认 configs/llm.yaml 路由</option>
              {(routing?.models ?? []).map((m) => (
                <option key={m.ref} value={m.ref}>
                  {m.ref} {m.knowledge_cutoff ? `(截止 ${m.knowledge_cutoff})` : ""}
                </option>
              ))}
            </select>
          </div>

          {selectedSnap?.is_synthetic && (
            <IntegrityBanner
              kind="synthetic"
              message="所选数据快照为合成数据：结果仅供演示验证，禁止上线（spec §8.6）"
            />
          )}

          {err && (
            <div role="alert" className="rounded-lg border border-red-300 bg-red-50 px-3 py-2 text-xs text-red-800">
              {err}
            </div>
          )}

          <div className="flex justify-end gap-2 pt-2">
            <button
              type="button"
              onClick={onClose}
              className="rounded-lg border border-[var(--border-1)] px-3.5 py-1.5 text-xs hover:bg-[var(--surface-0)]"
            >
              取消
            </button>
            <button
              type="submit"
              disabled={createRun.isPending}
              className="rounded-lg bg-slate-900 px-4 py-1.5 text-xs font-medium text-white hover:bg-slate-800 disabled:opacity-50 dark:bg-sky-600"
            >
              {createRun.isPending ? "创建中…" : "创建并查看"}
            </button>
          </div>
        </form>
      </div>
    </div>
  );
}

export function RunsPage() {
  const [params, setParams] = useSearchParams();
  const statusFilter = params.get("status") ?? "";
  const queryText = params.get("q") ?? "";
  const showNew = params.get("new") === "1";

  const { data, isLoading, error, refetch } = useRuns({
    status: statusFilter || undefined,
    limit: 50,
  });

  const items = (data?.items ?? []).filter((r) =>
    queryText.trim() ? r.goal.toLowerCase().includes(queryText.trim().toLowerCase()) || r.id.includes(queryText.trim()) : true,
  );

  const openNew = () => {
    const next = new URLSearchParams(params);
    next.set("new", "1");
    setParams(next);
  };

  const closeNew = () => {
    const next = new URLSearchParams(params);
    next.delete("new");
    setParams(next);
  };

  return (
    <div className="space-y-4">
      <PageHeader
        title="研究任务"
        subtitle="发起自动化因子研究、查看实时进度并处理人工审批"
        actions={
          <button
            type="button"
            onClick={openNew}
            className="inline-flex items-center gap-1.5 rounded-lg bg-slate-900 px-3.5 py-2 text-xs font-medium text-white hover:bg-slate-800 dark:bg-sky-600"
          >
            <Plus className="h-3.5 w-3.5" />
            新建研究
          </button>
        }
      />

      {/* 筛选栏 */}
      <div className="flex flex-wrap items-center gap-2">
        <select
          aria-label="按状态筛选"
          value={statusFilter}
          onChange={(e) => {
            const next = new URLSearchParams(params);
            if (e.target.value) next.set("status", e.target.value);
            else next.delete("status");
            setParams(next);
          }}
          className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-2)] px-3 py-1.5 text-xs"
        >
          <option value="">全部状态</option>
          {Object.entries(RUN_STATUS_LABEL).map(([k, v]) => (
            <option key={k} value={k}>
              {v}
            </option>
          ))}
        </select>

        <input
          type="search"
          aria-label="搜索研究目标"
          value={queryText}
          onChange={(e) => {
            const next = new URLSearchParams(params);
            if (e.target.value) next.set("q", e.target.value);
            else next.delete("q");
            setParams(next);
          }}
          placeholder="搜索研究目标或 run_id…"
          className="w-64 rounded-lg border border-[var(--border-1)] bg-[var(--surface-2)] px-3 py-1.5 text-xs"
        />
      </div>

      {error && <ErrorState error={error} onRetry={() => void refetch()} />}

      {isLoading ? (
        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-8 text-center text-xs text-[var(--ink-muted)]">
          正在加载研究任务…
        </div>
      ) : items.length === 0 ? (
        <EmptyState
          title="还没有研究任务"
          description="点击「新建研究」发起首个因子假设探索闭环。"
          action={
            <button
              type="button"
              onClick={openNew}
              className="rounded-lg bg-slate-900 px-3.5 py-1.5 text-xs font-medium text-white dark:bg-sky-600"
            >
              + 新建研究
            </button>
          }
        />
      ) : (
        <div className="overflow-x-auto rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)]">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-[var(--border-1)] bg-[var(--surface-1)] text-[var(--ink-muted)]">
              <tr>
                <th className="px-3.5 py-2.5 font-medium">ID</th>
                <th className="px-3.5 py-2.5 font-medium">研究目标</th>
                <th className="px-3.5 py-2.5 font-medium">状态</th>
                <th className="px-3.5 py-2.5 font-medium">结论</th>
                <th className="px-3.5 py-2.5 font-medium">Trials</th>
                <th className="px-3.5 py-2.5 font-medium">LLM 成本</th>
                <th className="px-3.5 py-2.5 font-medium">创建时间</th>
                <th className="px-3.5 py-2.5 font-medium">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border-1)]">
              {items.map((r) => (
                <tr
                  key={r.id}
                  className={r.status === "awaiting_approval" ? "bg-amber-50/40 dark:bg-amber-950/20" : ""}
                >
                  <td className="px-3.5 py-2.5 font-mono">
                    <Link to={`/runs/${r.id}`} className="text-sky-600 hover:underline">
                      {r.id.slice(0, 14)}…
                    </Link>
                  </td>
                  <td className="max-w-xs truncate px-3.5 py-2.5 font-medium text-[var(--ink-1)]">
                    <Link to={`/runs/${r.id}`} className="hover:underline">
                      {r.goal}
                    </Link>
                  </td>
                  <td className="px-3.5 py-2.5">
                    <StatusBadge status={r.status} labelMap={RUN_STATUS_LABEL} />
                  </td>
                  <td className="px-3.5 py-2.5 text-[var(--ink-2)]">
                    {r.outcome ? labelOf(RUN_OUTCOME_LABEL, r.outcome) : "—"}
                  </td>
                  <td className="px-3.5 py-2.5 tabular-nums">
                    {r.budget.trials_used} / {r.budget.max_trials}
                  </td>
                  <td className="px-3.5 py-2.5">
                    <Num value={r.budget.llm_cost_usd} kind="usd" />
                  </td>
                  <td className="px-3.5 py-2.5 text-[var(--ink-muted)]">{formatDateTime(r.created_at)}</td>
                  <td className="px-3.5 py-2.5">
                    {r.status === "awaiting_approval" ? (
                      <Link
                        to="/approvals?status=pending"
                        className="rounded bg-amber-500 px-2 py-1 text-[11px] font-medium text-white hover:bg-amber-600"
                      >
                        去审批
                      </Link>
                    ) : (
                      <Link to={`/runs/${r.id}`} className="text-sky-600 hover:underline">
                        详情
                      </Link>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {showNew && <NewRunDialog onClose={closeNew} />}
    </div>
  );
}
