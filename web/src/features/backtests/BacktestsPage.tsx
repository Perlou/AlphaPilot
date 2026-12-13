/**
 * 回测列表与回测报告页（frontend.md §6.6）。
 */

import { Link, useParams } from "react-router";
import { useBacktestDetail, useBacktests } from "../../api/queries";
import {
  CopyButton,
  EmptyState,
  ErrorState,
  EvidenceBadge,
  IntegrityBanner,
  Num,
  PageHeader,
  SignedNum,
  StatTile,
  StatusBadge,
} from "../../components/common/Common";
import { formatDateTime } from "../../lib/format";

function numMetric(m: Record<string, unknown>, key: string): number | null {
  const v = m[key];
  return typeof v === "number" && Number.isFinite(v) ? v : null;
}

export function BacktestsListPage() {
  const { data, isLoading, error, refetch } = useBacktests();
  const items = data?.items ?? [];

  return (
    <div className="space-y-4">
      <PageHeader title="回测记录" subtitle="样本内与留出集成本后回测结果与可复现 manifest" />
      {error && <ErrorState error={error} onRetry={() => void refetch()} />}
      {isLoading ? (
        <div className="p-8 text-center text-xs text-[var(--ink-muted)]">正在加载回测记录…</div>
      ) : items.length === 0 ? (
        <EmptyState title="暂无回测记录" description="完成研究任务的回测阶段后将在此汇总展示。" />
      ) : (
        <div className="overflow-x-auto rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)]">
          <table className="w-full text-left text-xs">
            <thead className="border-b border-[var(--border-1)] bg-[var(--surface-1)] text-[var(--ink-muted)]">
              <tr>
                <th className="px-3.5 py-2.5">ID</th>
                <th className="px-3.5 py-2.5">窗口</th>
                <th className="px-3.5 py-2.5">证据等级</th>
                <th className="px-3.5 py-2.5">年化收益</th>
                <th className="px-3.5 py-2.5">Sharpe</th>
                <th className="px-3.5 py-2.5">最大回撤</th>
                <th className="px-3.5 py-2.5">创建时间</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border-1)]">
              {items.map((bt) => (
                <tr key={bt.id}>
                  <td className="px-3.5 py-2.5 font-mono">
                    <Link to={`/backtests/${bt.id}`} className="text-sky-600 hover:underline">
                      {bt.id.slice(0, 14)}…
                    </Link>
                  </td>
                  <td className="px-3.5 py-2.5">
                    <StatusBadge status={bt.window} />
                  </td>
                  <td className="px-3.5 py-2.5">
                    <EvidenceBadge level={bt.evidence_level} />
                  </td>
                  <td className="px-3.5 py-2.5">
                    <SignedNum value={numMetric(bt.metrics, "ann_ret") ?? numMetric(bt.metrics, "cagr")} />
                  </td>
                  <td className="px-3.5 py-2.5">
                    <Num value={numMetric(bt.metrics, "sharpe")} digits={2} />
                  </td>
                  <td className="px-3.5 py-2.5">
                    <Num value={numMetric(bt.metrics, "max_drawdown") ?? numMetric(bt.metrics, "mdd")} kind="pct" />
                  </td>
                  <td className="px-3.5 py-2.5 text-[var(--ink-muted)]">{formatDateTime(bt.created_at)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </div>
  );
}

export function BacktestDetailPage() {
  const { backtestId = "" } = useParams();
  const { data: bt, isLoading, error, refetch } = useBacktestDetail(backtestId);

  if (isLoading) return <div className="p-8 text-center text-xs text-[var(--ink-muted)]">正在加载回测报告…</div>;
  if (error || !bt) return <ErrorState error={error ?? new Error("未找到回测")} onRetry={() => void refetch()} />;

  return (
    <div className="space-y-4">
      <PageHeader
        title={`回测报告 ${bt.id}`}
        subtitle={`窗口 ${bt.window} · 快照 ${bt.snapshot_id}`}
        actions={
          <>
            <EvidenceBadge level={bt.evidence_level} />
            {bt.run_id && (
              <Link
                to={`/runs/${bt.run_id}`}
                className="rounded-lg border border-[var(--border-1)] px-3 py-1.5 text-xs hover:bg-[var(--surface-0)]"
              >
                查看所属 Run
              </Link>
            )}
          </>
        }
      />

      {bt.is_synthetic && (
        <IntegrityBanner
          kind="synthetic"
          message="当前回测基于合成数据快照，仅供流程演示，不代表真实市场表现（spec §8.6）"
        />
      )}

      <div className="grid gap-3 md:grid-cols-4">
        <StatTile
          label="年化收益（成本后）"
          value={<SignedNum value={numMetric(bt.metrics, "ann_ret") ?? numMetric(bt.metrics, "cagr")} />}
        />
        <StatTile label="Sharpe" value={<Num value={numMetric(bt.metrics, "sharpe")} digits={2} />} />
        <StatTile
          label="最大回撤"
          value={<Num value={numMetric(bt.metrics, "max_drawdown") ?? numMetric(bt.metrics, "mdd")} kind="pct" />}
        />
        <StatTile
          label="换手率"
          value={<Num value={numMetric(bt.metrics, "turnover") ?? numMetric(bt.metrics, "ann_turnover")} digits={2} />}
        />
      </div>

      <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
        <div className="mb-2 flex items-center justify-between">
          <h2 className="text-sm font-semibold">完整指标与配置</h2>
          <CopyButton text={JSON.stringify(bt, null, 2)} label="复制 JSON" />
        </div>
        <pre className="overflow-x-auto rounded-lg bg-[var(--surface-0)] p-3 font-mono text-xs text-[var(--ink-2)]">
          {JSON.stringify({ config: bt.config, metrics: bt.metrics, nav_path: bt.nav_path }, null, 2)}
        </pre>
      </div>
    </div>
  );
}
