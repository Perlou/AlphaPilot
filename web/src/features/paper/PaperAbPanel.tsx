/**
 * M9 多 strategy_version 并行模拟盘 A/B 对比面板。
 *
 * 严格遵循诚实性宪章：
 * - 仅对 Champion 与 Challenger 共同交易日交集做重基准对比；
 * - 共同交易日不足 60 天或存在未对账日期时通过 IntegrityBanner 醒目提示。
 */

import { GitCompareArrows, Lock, Plus } from "lucide-react";
import { useMemo, useState, type FormEvent } from "react";
import {
  useCreatePaperAbExperiment,
  usePaperAbExperiments,
  usePaperCompare,
  useStrategyVersions,
} from "../../api/queries";
import type { PaperAccountOut } from "../../api/types";
import { useCan } from "../../auth/useCan";
import { EChart, type EChartsOption } from "../../components/charts/EChart";
import {
  EmptyState,
  ErrorState,
  IntegrityBanner,
  Num,
  SignedNum,
  StatTile,
  StatusBadge,
} from "../../components/common/Common";

export function PaperAbPanel({ accounts }: { accounts: PaperAccountOut[] }) {
  const can = useCan();
  const isApprover = can("approver");

  const experiments = usePaperAbExperiments();
  const versions = useStrategyVersions();
  const createExp = useCreatePaperAbExperiment();

  const defaultA = accounts[0]?.id ?? "";
  const defaultB = accounts[1]?.id ?? "";
  const [accountA, setAccountA] = useState(defaultA);
  const [accountB, setAccountB] = useState(defaultB);

  const effA = accountA || defaultA;
  const effB = accountB || defaultB;
  const compare = usePaperCompare(effA, effB);

  // 新建 A/B 实验表单
  const [showCreate, setShowCreate] = useState(false);
  const [expName, setExpName] = useState("");
  const [champSv, setChampSv] = useState("");
  const [challSv, setChallSv] = useState("");
  const [expMode, setExpMode] = useState<"forward" | "replay">("forward");
  const [expNotes, setExpNotes] = useState("");
  const [createErr, setCreateErr] = useState<string | null>(null);

  const chartOption: EChartsOption = useMemo(() => {
    const pts = compare.data?.series ?? [];
    return {
      tooltip: { trigger: "axis" },
      legend: { top: 0, data: ["Champion 重基准 NAV", "Challenger 重基准 NAV", "相对净值 (B/A)"] },
      grid: { left: 52, right: 52, top: 36, bottom: 28 },
      xAxis: { type: "category", data: pts.map((p) => p.trade_date) },
      yAxis: [
        { type: "value", name: "重基准 NAV", scale: true },
        { type: "value", name: "B/A 相对", scale: true },
      ],
      series: [
        {
          name: "Champion 重基准 NAV",
          type: "line",
          showSymbol: false,
          data: pts.map((p) => p.champion_nav),
          lineStyle: { width: 2, color: "#64748b" },
        },
        {
          name: "Challenger 重基准 NAV",
          type: "line",
          showSymbol: false,
          data: pts.map((p) => p.challenger_nav),
          lineStyle: { width: 2.5, color: "#0284c7" },
        },
        {
          name: "相对净值 (B/A)",
          type: "line",
          yAxisIndex: 1,
          showSymbol: false,
          data: pts.map((p) => p.spread_nav),
          lineStyle: { width: 1.5, type: "dashed", color: "#d97706" },
        },
      ],
    };
  }, [compare.data]);

  const handleCreateSubmit = async (e: FormEvent) => {
    e.preventDefault();
    setCreateErr(null);
    const svList = versions.data?.items ?? [];
    const effChamp = champSv || svList[1]?.id || svList[0]?.id || "";
    const effChall = challSv || svList[0]?.id || "";
    if (!expName.trim() || !effChamp || !effChall) {
      setCreateErr("请填写实验名称并选择两个不同的策略版本");
      return;
    }
    try {
      const created = await createExp.mutateAsync({
        name: expName.trim(),
        champion_sv_id: effChamp,
        challenger_sv_id: effChall,
        mode: expMode,
        notes: expNotes.trim(),
      });
      setAccountA(created.champion_account_id);
      setAccountB(created.challenger_account_id);
      setShowCreate(false);
      setExpName("");
      setExpNotes("");
    } catch (ex) {
      setCreateErr(ex instanceof Error ? ex.message : "创建 A/B 实验失败");
    }
  };

  return (
    <div className="space-y-4">
      {/* 已注册 A/B 实验列表与新建入口 */}
      <section className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <GitCompareArrows className="h-4 w-4 text-sky-500" />
            <h2 className="text-sm font-semibold text-[var(--ink-1)]">并行策略版本 A/B 实验</h2>
          </div>
          {isApprover && (
            <button
              type="button"
              onClick={() => setShowCreate((v) => !v)}
              className="inline-flex items-center gap-1 rounded-lg bg-slate-900 px-3 py-1.5 text-xs font-medium text-white hover:bg-slate-800 dark:bg-sky-600"
            >
              <Plus className="h-3.5 w-3.5" />
              <span>新建 A/B 实验</span>
            </button>
          )}
        </div>

        {showCreate && (
          <form
            onSubmit={handleCreateSubmit}
            className="mb-4 grid grid-cols-1 gap-2.5 rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] p-3 text-xs md:grid-cols-12"
          >
            <input
              type="text"
              value={expName}
              onChange={(e) => setExpName(e.target.value)}
              placeholder="实验名称（如：v1基线 vs v2另类情绪）"
              className="rounded border border-[var(--border-1)] bg-[var(--surface-2)] px-2.5 py-1.5 md:col-span-4"
            />
            <select
              aria-label="选择 Champion 策略版本"
              value={champSv}
              onChange={(e) => setChampSv(e.target.value)}
              className="rounded border border-[var(--border-1)] bg-[var(--surface-2)] px-2 py-1.5 md:col-span-3"
            >
              <option value="">Champion 版本（旧/对照）</option>
              {(versions.data?.items ?? []).map((sv) => (
                <option key={sv.id} value={sv.id}>
                  v{sv.seq} · {sv.name} ({sv.status})
                </option>
              ))}
            </select>
            <select
              aria-label="选择 Challenger 策略版本"
              value={challSv}
              onChange={(e) => setChallSv(e.target.value)}
              className="rounded border border-[var(--border-1)] bg-[var(--surface-2)] px-2 py-1.5 md:col-span-3"
            >
              <option value="">Challenger 版本（新/实验）</option>
              {(versions.data?.items ?? []).map((sv) => (
                <option key={sv.id} value={sv.id}>
                  v{sv.seq} · {sv.name} ({sv.status})
                </option>
              ))}
            </select>
            <select
              aria-label="选择运行模式"
              value={expMode}
              onChange={(e) => setExpMode(e.target.value === "replay" ? "replay" : "forward")}
              className="rounded border border-[var(--border-1)] bg-[var(--surface-2)] px-2 py-1.5 md:col-span-2"
            >
              <option value="forward">前向影子 (forward)</option>
              <option value="replay">历史回放 (replay)</option>
            </select>
            <input
              type="text"
              value={expNotes}
              onChange={(e) => setExpNotes(e.target.value)}
              placeholder="实验说明（可选）"
              className="rounded border border-[var(--border-1)] bg-[var(--surface-2)] px-2.5 py-1.5 md:col-span-10"
            />
            <button
              type="submit"
              disabled={createExp.isPending}
              className="rounded bg-sky-600 px-3 py-1.5 font-medium text-white hover:bg-sky-500 disabled:opacity-50 md:col-span-2"
            >
              {createExp.isPending ? "创建中…" : "确认创建"}
            </button>
            {createErr && <div className="text-red-600 md:col-span-12">{createErr}</div>}
          </form>
        )}

        {(experiments.data?.items.length ?? 0) > 0 ? (
          <div className="grid gap-2 md:grid-cols-2">
            {experiments.data?.items.map((exp) => {
              const selected = effA === exp.champion_account_id && effB === exp.challenger_account_id;
              return (
                <button
                  key={exp.id}
                  type="button"
                  onClick={() => {
                    setAccountA(exp.champion_account_id);
                    setAccountB(exp.challenger_account_id);
                  }}
                  className={`rounded-lg border p-3 text-left text-xs transition-colors ${
                    selected
                      ? "border-sky-500 bg-sky-50/60 dark:bg-sky-950/30"
                      : "border-[var(--border-1)] bg-[var(--surface-1)] hover:border-sky-300"
                  }`}
                >
                  <div className="flex items-center justify-between gap-2">
                    <span className="font-semibold text-[var(--ink-1)]">{exp.name}</span>
                    <StatusBadge status={exp.status} />
                  </div>
                  <div className="mt-1.5 flex flex-wrap items-center gap-2 font-mono text-[11px] text-[var(--ink-2)]">
                    <span className="inline-flex items-center gap-1">
                      <Lock className="h-3 w-3 text-amber-600" />
                      A: {exp.champion_account_id} (v{exp.champion_sv_seq})
                    </span>
                    <span>vs</span>
                    <span className="inline-flex items-center gap-1">
                      <Lock className="h-3 w-3 text-sky-600" />
                      B: {exp.challenger_account_id} (v{exp.challenger_sv_seq})
                    </span>
                  </div>
                </button>
              );
            })}
          </div>
        ) : (
          <div className="text-xs text-[var(--ink-muted)]">
            暂无已注册的 A/B 实验，可在下方直接任选两个模拟盘账户对比，或点击「新建 A/B 实验」创建版本锁定的影子账户对。
          </div>
        )}
      </section>

      {/* 双账户选择器 */}
      <section className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
        <div className="mb-3 flex flex-wrap items-center gap-3 text-xs">
          <label className="flex items-center gap-1.5">
            <span className="font-medium text-[var(--ink-2)]">Champion (A)</span>
            <select
              aria-label="选择 Champion 账户"
              value={effA}
              onChange={(e) => setAccountA(e.target.value)}
              className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5"
            >
              {accounts.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.id} {a.strategy_version_seq ? `(v${a.strategy_version_seq})` : ""}{" "}
                  {a.pin_strategy_version ? "[锁定]" : ""}
                </option>
              ))}
            </select>
          </label>
          <span className="font-semibold text-[var(--ink-muted)]">VS</span>
          <label className="flex items-center gap-1.5">
            <span className="font-medium text-[var(--ink-2)]">Challenger (B)</span>
            <select
              aria-label="选择 Challenger 账户"
              value={effB}
              onChange={(e) => setAccountB(e.target.value)}
              className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5"
            >
              {accounts.map((a) => (
                <option key={a.id} value={a.id}>
                  {a.id} {a.strategy_version_seq ? `(v${a.strategy_version_seq})` : ""}{" "}
                  {a.pin_strategy_version ? "[锁定]" : ""}
                </option>
              ))}
            </select>
          </label>
          {compare.data && compare.data.n_common_days > 0 && (
            <span className="ml-auto font-mono text-[11px] text-[var(--ink-muted)]">
              共同交易日：{compare.data.date_start} ~ {compare.data.date_end}（{compare.data.n_common_days} 天）
            </span>
          )}
        </div>

        {accounts.length < 2 || effA === effB ? (
          <EmptyState
            title="需要至少两个不同的模拟盘账户"
            description="使用「新建 A/B 实验」或 `ap trade ab-create` 创建版本锁定的并行模拟盘账户对后，即可在此执行对齐对比。"
          />
        ) : compare.isError ? (
          <ErrorState error={compare.error} onRetry={() => void compare.refetch()} />
        ) : compare.data ? (
          <div className="space-y-4">
            {/* 诚实性警示横幅 */}
            {compare.data.warnings.map((w) => (
              <IntegrityBanner
                key={w.code}
                kind={w.code === "unreconciled_days_present" ? "faithfulness" : "contamination"}
                message={w.message}
              />
            ))}

            {compare.data.spread_metrics && compare.data.champion_metrics && compare.data.challenger_metrics ? (
              <>
                {/* 超额检验 KPI 卡片 */}
                <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
                  <StatTile
                    label="累计超额收益 (B - A)"
                    value={<SignedNum value={compare.data.spread_metrics.cum_excess_return} />}
                    hint={`年化超额：${(compare.data.spread_metrics.ann_excess_return * 100).toFixed(2)}%`}
                  />
                  <StatTile
                    label="信息比率 (IR)"
                    value={<Num value={compare.data.spread_metrics.information_ratio} digits={3} />}
                    hint={`跟踪误差：${(compare.data.spread_metrics.tracking_error * 100).toFixed(2)}%`}
                  />
                  <StatTile
                    label="配对 t 值 / 双侧 p 值"
                    value={
                      <span className="font-mono text-base">
                        <Num value={compare.data.spread_metrics.paired_t_stat} digits={2} /> /{" "}
                        <Num value={compare.data.spread_metrics.p_value} kind="pvalue" />
                      </span>
                    }
                    hint={`配对收益观测数：${compare.data.spread_metrics.n_return_obs}`}
                  />
                  <StatTile
                    label="日超额胜率"
                    value={<Num value={compare.data.spread_metrics.daily_win_rate} kind="pct" />}
                    hint={`费用差：¥${compare.data.spread_metrics.fee_diff.toFixed(2)}`}
                  />
                </div>

                {/* 对齐净值叠加曲线 */}
                <EChart option={chartOption} height={260} ariaLabel="多策略版本 A/B 重基准净值对比图" />

                {/* 双腿明细对比表 */}
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-[var(--border-1)] text-[var(--ink-muted)]">
                      <tr>
                        <th className="py-2">角色 / 账户</th>
                        <th className="py-2">策略版本</th>
                        <th className="py-2 text-right">累计收益</th>
                        <th className="py-2 text-right">年化收益</th>
                        <th className="py-2 text-right">Sharpe</th>
                        <th className="py-2 text-right">最大回撤</th>
                        <th className="py-2 text-right">平均换手</th>
                        <th className="py-2 text-right">累计费用</th>
                        <th className="py-2 text-right">对账通过</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[var(--border-1)]">
                      {[
                        { label: "Champion (A)", acc: compare.data.champion, m: compare.data.champion_metrics },
                        { label: "Challenger (B)", acc: compare.data.challenger, m: compare.data.challenger_metrics },
                      ].map((row) => (
                        <tr key={row.label}>
                          <td className="py-2">
                            <span className="font-semibold">{row.label}</span>{" "}
                            <span className="font-mono text-[var(--ink-muted)]">{row.acc.id}</span>
                          </td>
                          <td className="py-2 font-mono">
                            v{row.acc.strategy_version_seq ?? "?"} · {row.acc.strategy_version_name ?? row.acc.strategy_version_id}
                          </td>
                          <td className="py-2 text-right">
                            <SignedNum value={row.m.cum_return} />
                          </td>
                          <td className="py-2 text-right">
                            <SignedNum value={row.m.ann_return} />
                          </td>
                          <td className="py-2 text-right">
                            <Num value={row.m.sharpe} digits={2} />
                          </td>
                          <td className="py-2 text-right text-[var(--down)]">
                            <Num value={row.m.max_drawdown} kind="pct" />
                          </td>
                          <td className="py-2 text-right">
                            <Num value={row.m.avg_turnover} kind="pct" />
                          </td>
                          <td className="py-2 text-right">
                            <Num value={row.m.total_fees} kind="cny" />
                          </td>
                          <td className="py-2 text-right font-mono">
                            {row.m.reconciled_days}/{row.m.n_days}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              </>
            ) : (
              <EmptyState title="尚无共同交易日净值数据" />
            )}
          </div>
        ) : null}
      </section>
    </div>
  );
}
