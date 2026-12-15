/**
 * 模拟盘监控页：Kill-switch 面板 + 对账 + NAV 曲线 + 持仓/订单/成交表（frontend.md §6.7）。
 */

import { Lock } from "lucide-react";
import { useState } from "react";
import { Link, useParams } from "react-router";
import {
  useEngageKillSwitch,
  useKillSwitch,
  usePaperAccounts,
  usePaperNav,
  usePaperOrders,
  usePaperPositions,
  usePaperRecon,
  usePaperTrades,
  useRequestReleaseKillSwitch,
} from "../../api/queries";
import { useCan } from "../../auth/useCan";
import { EChart } from "../../components/charts/EChart";
import {
  EmptyState,
  Num,
  PageHeader,
  SignedNum,
  StatusBadge,
} from "../../components/common/Common";
import { formatDateTime } from "../../lib/format";
import { PaperAbPanel } from "./PaperAbPanel";

export function PaperPage() {
  const { acct } = useParams();
  const accountId = acct || "paper-main";
  const can = useCan();
  const isAdmin = can("admin");

  const { data: accounts } = usePaperAccounts();
  const { data: ks } = useKillSwitch();
  const { data: recon } = usePaperRecon(accountId);
  const { data: navData } = usePaperNav(accountId);
  const { data: posData } = usePaperPositions(accountId);
  const { data: ordData } = usePaperOrders(accountId);
  const { data: trdData } = usePaperTrades(accountId);
  const engageKs = useEngageKillSwitch();
  const releaseKs = useRequestReleaseKillSwitch();

  const [viewMode, setViewMode] = useState<"monitor" | "ab">("monitor");
  const [tab, setTab] = useState<"positions" | "orders" | "trades">("positions");
  const [ksModal, setKsModal] = useState<"engage" | "release" | null>(null);
  const [ksReason, setKsReason] = useState("");
  const [ksErr, setKsErr] = useState<string | null>(null);

  const navItems = navData?.items ?? [];
  const latestNav = navItems[navItems.length - 1];
  const navOption = {
    grid: { left: 48, right: 16, top: 24, bottom: 28 },
    tooltip: { trigger: "axis" },
    legend: { top: 0 },
    xAxis: { type: "category", data: navItems.map((n) => n.trade_date) },
    yAxis: { type: "value", scale: true },
    series: [
      {
        name: "策略 NAV",
        type: "line",
        data: navItems.map((n) => n.nav),
        showSymbol: false,
        lineStyle: { width: 2, color: "#2a78d6" },
      },
      {
        name: "基准 NAV",
        type: "line",
        data: navItems.map((n) => n.bench_nav),
        showSymbol: false,
        lineStyle: { width: 2, type: "dashed", color: "#898781" },
      },
    ],
  };

  const submitKs = async () => {
    setKsErr(null);
    try {
      if (ksModal === "engage") await engageKs.mutateAsync(ksReason);
      else if (ksModal === "release") await releaseKs.mutateAsync(ksReason);
      setKsModal(null);
      setKsReason("");
    } catch (ex) {
      setKsErr(ex instanceof Error ? ex.message : "操作失败");
    }
  };

  const accountList = accounts?.items ?? [];

  return (
    <div className="space-y-4">
      <PageHeader
        title={`模拟盘 · ${accountId}`}
        subtitle={`账户数：${accountList.length} · 所有实盘/模拟盘风控均由确定性代码执行`}
        actions={
          <div className="flex rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] p-0.5 text-xs">
            <button
              type="button"
              onClick={() => setViewMode("monitor")}
              className={`rounded-md px-3 py-1 font-medium ${
                viewMode === "monitor"
                  ? "bg-slate-900 text-white dark:bg-sky-600"
                  : "text-[var(--ink-2)] hover:text-[var(--ink-1)]"
              }`}
            >
              单账户监控
            </button>
            <button
              type="button"
              onClick={() => setViewMode("ab")}
              className={`rounded-md px-3 py-1 font-medium ${
                viewMode === "ab"
                  ? "bg-slate-900 text-white dark:bg-sky-600"
                  : "text-[var(--ink-2)] hover:text-[var(--ink-1)]"
              }`}
            >
              多版本 A/B 对比
            </button>
          </div>
        }
      />

      {/* 多账户快速切换栏 */}
      {accountList.length > 0 && (
        <div className="flex flex-wrap items-center gap-2 text-xs">
          {accountList.map((a) => {
            const active = viewMode === "monitor" && a.id === accountId;
            return (
              <Link
                key={a.id}
                to={`/paper/${encodeURIComponent(a.id)}`}
                onClick={() => setViewMode("monitor")}
                className={`inline-flex items-center gap-1.5 rounded-full border px-3 py-1 transition-colors ${
                  active
                    ? "border-slate-900 bg-slate-900 text-white dark:border-sky-600 dark:bg-sky-600"
                    : "border-[var(--border-1)] bg-[var(--surface-2)] text-[var(--ink-2)] hover:text-[var(--ink-1)]"
                }`}
              >
                <span className="font-mono font-medium">{a.id}</span>
                {a.strategy_version_seq !== null && <span className="opacity-80">v{a.strategy_version_seq}</span>}
                {a.pin_strategy_version && <Lock className="h-3 w-3 opacity-80" aria-label="版本已锁定" />}
              </Link>
            );
          })}
        </div>
      )}

      {viewMode === "ab" ? (
        <PaperAbPanel accounts={accountList} />
      ) : (
        <>

      {/* 三张状态卡片 */}
      <div className="grid gap-4 md:grid-cols-3">
        <div
          className={`rounded-xl border p-4 text-xs ${
            ks?.engaged
              ? "border-red-400 bg-red-600 text-white"
              : "border-[var(--border-1)] bg-[var(--surface-2)]"
          }`}
        >
          <div className="font-semibold">Kill-switch 风控总闸</div>
          <div className="mt-2 text-sm font-medium">
            {ks?.engaged ? `⛔ 交易已暂停：${ks.reason ?? ""}` : "● 交易正常"}
          </div>
          {ks?.engaged && ks.engaged_at && (
            <div className="mt-1 opacity-90">
              {ks.engaged_by} · {formatDateTime(ks.engaged_at)}
            </div>
          )}
          {isAdmin && (
            <div className="mt-3 flex gap-2">
              {!ks?.engaged ? (
                <button
                  type="button"
                  onClick={() => {
                    setKsReason("");
                    setKsModal("engage");
                  }}
                  className="rounded bg-red-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-red-700"
                >
                  手动暂停交易
                </button>
              ) : (
                <button
                  type="button"
                  onClick={() => {
                    setKsReason("");
                    setKsModal("release");
                  }}
                  className="rounded bg-white px-2.5 py-1 text-xs font-medium text-red-700 hover:bg-red-50"
                >
                  申请解除暂停（需 admin 审批）
                </button>
              )}
              {ks?.release_approval_id && (
                <Link to={`/approvals?id=${ks.release_approval_id}`} className="underline">
                  查看解除审批
                </Link>
              )}
            </div>
          )}
        </div>

        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 text-xs">
          <div className="font-semibold">每日对账</div>
          <div className="mt-2 flex items-center gap-2">
            <StatusBadge status={recon?.status ?? "none"} />
            <span className="font-mono text-[var(--ink-2)]">{recon?.trade_date ?? "暂无对账记录"}</span>
          </div>
          {recon && recon.diffs.length > 0 && (
            <div className="mt-2 text-red-700">发现 {recon.diffs.length} 处持仓/资金差异</div>
          )}
        </div>

        <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 text-xs">
          <div className="font-semibold">最新净值与日收益</div>
          <div className="mt-2 flex items-baseline gap-3">
            <span className="text-lg font-semibold tabular-nums">
              <Num value={latestNav?.nav} digits={4} />
            </span>
            <SignedNum value={latestNav?.daily_ret} />
          </div>
          <div className="mt-1 text-[var(--ink-muted)]">
            最新权益：<Num value={latestNav?.equity} kind="cny" />
          </div>
        </div>
      </div>

      {/* NAV 曲线 */}
      <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
        <h2 className="mb-2 text-sm font-semibold">净值曲线（NAV vs 基准）</h2>
        {navItems.length > 0 ? (
          <EChart option={navOption} height={240} ariaLabel="模拟盘净值曲线" />
        ) : (
          <EmptyState
            title="尚无生产策略与模拟盘数据"
            description="在因子库将已批准因子发起上线并由每日流水线执行后，此处将展示实盘口径净值、持仓与成交。"
            action={
              <Link to="/factors" className="rounded-lg border border-[var(--border-1)] px-3 py-1.5 text-xs">
                前往因子库
              </Link>
            }
          />
        )}
      </div>

      {/* 持仓 / 订单 / 成交 Tabs */}
      <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
        <div className="mb-3 flex gap-2 border-b border-[var(--border-1)] pb-2 text-xs">
          {[
            { id: "positions" as const, label: `持仓 (${posData?.items.length ?? 0})` },
            { id: "orders" as const, label: `订单 (${ordData?.items.length ?? 0})` },
            { id: "trades" as const, label: `成交 (${trdData?.items.length ?? 0})` },
          ].map((t) => (
            <button
              key={t.id}
              type="button"
              onClick={() => setTab(t.id)}
              className={`rounded-lg px-3 py-1 font-medium ${
                tab === t.id ? "bg-slate-900 text-white dark:bg-sky-600" : "text-[var(--ink-2)]"
              }`}
            >
              {t.label}
            </button>
          ))}
        </div>

        {tab === "positions" &&
          ((posData?.items.length ?? 0) === 0 ? (
            <EmptyState title="当前空仓" />
          ) : (
            <table className="w-full text-left text-xs">
              <thead className="text-[var(--ink-muted)]">
                <tr>
                  <th className="py-1.5">代码</th>
                  <th className="py-1.5">数量</th>
                  <th className="py-1.5">可卖(T+1)</th>
                  <th className="py-1.5">成本价</th>
                  <th className="py-1.5">收盘价</th>
                  <th className="py-1.5">市值</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-1)]">
                {posData?.items.map((p) => (
                  <tr key={p.symbol}>
                    <td className="py-2 font-mono">{p.symbol}</td>
                    <td className="py-2 tabular-nums">{p.volume}</td>
                    <td className="py-2 tabular-nums">{p.yd_volume}</td>
                    <td className="py-2"><Num value={p.avg_price} digits={2} /></td>
                    <td className="py-2"><Num value={p.close_price} digits={2} /></td>
                    <td className="py-2"><Num value={p.market_value} kind="cny" /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          ))}

        {tab === "orders" &&
          ((ordData?.items.length ?? 0) === 0 ? (
            <EmptyState title="暂无订单记录" />
          ) : (
            <table className="w-full text-left text-xs">
              <thead className="text-[var(--ink-muted)]">
                <tr>
                  <th className="py-1.5">日期</th>
                  <th className="py-1.5">代码</th>
                  <th className="py-1.5">方向</th>
                  <th className="py-1.5">价格</th>
                  <th className="py-1.5">成交/委托</th>
                  <th className="py-1.5">状态</th>
                  <th className="py-1.5">说明</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-1)]">
                {ordData?.items.map((o) => (
                  <tr key={o.id}>
                    <td className="py-2 font-mono">{o.trade_date}</td>
                    <td className="py-2 font-mono">{o.symbol}</td>
                    <td className="py-2">{o.direction}</td>
                    <td className="py-2"><Num value={o.price} digits={2} /></td>
                    <td className="py-2 tabular-nums">
                      {o.traded}/{o.volume}
                    </td>
                    <td className="py-2"><StatusBadge status={o.status} /></td>
                    <td className="py-2 text-[var(--ink-muted)]">{o.reason || "—"}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          ))}

        {tab === "trades" &&
          ((trdData?.items.length ?? 0) === 0 ? (
            <EmptyState title="暂无成交记录" />
          ) : (
            <table className="w-full text-left text-xs">
              <thead className="text-[var(--ink-muted)]">
                <tr>
                  <th className="py-1.5">成交号</th>
                  <th className="py-1.5">代码</th>
                  <th className="py-1.5">方向</th>
                  <th className="py-1.5">成交价</th>
                  <th className="py-1.5">数量</th>
                  <th className="py-1.5">费用</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-1)]">
                {trdData?.items.map((t) => (
                  <tr key={t.id}>
                    <td className="py-2 font-mono">{t.trade_id}</td>
                    <td className="py-2 font-mono">{t.symbol}</td>
                    <td className="py-2">{t.direction}</td>
                    <td className="py-2"><Num value={t.price} digits={2} /></td>
                    <td className="py-2 tabular-nums">{t.volume}</td>
                    <td className="py-2"><Num value={t.fee} kind="cny" /></td>
                  </tr>
                ))}
              </tbody>
            </table>
          ))}
      </div>

      {ksModal && (
        <div role="alertdialog" aria-modal="true" className="fixed inset-0 z-50 flex items-center justify-center bg-black/50 p-4">
          <div className="w-full max-w-md rounded-2xl border border-[var(--border-1)] bg-[var(--surface-2)] p-5 shadow-xl">
            <h3 className="text-base font-semibold">
              {ksModal === "engage" ? "确认手动暂停全局交易？" : "发起解除 Kill-switch 审批"}
            </h3>
            <textarea
              rows={3}
              value={ksReason}
              onChange={(e) => setKsReason(e.target.value)}
              placeholder={ksModal === "engage" ? "请输入暂停原因（至少 5 字）" : "请输入解除理由（至少 10 字）"}
              className="mt-3 w-full rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] p-2.5 text-xs"
            />
            {ksErr && <div className="mt-2 text-xs text-red-600">{ksErr}</div>}
            <div className="mt-4 flex justify-end gap-2">
              <button
                type="button"
                onClick={() => setKsModal(null)}
                className="rounded-lg border border-[var(--border-1)] px-3 py-1.5 text-xs"
              >
                取消
              </button>
              <button
                type="button"
                onClick={() => void submitKs()}
                className="rounded-lg bg-red-600 px-3.5 py-1.5 text-xs font-medium text-white"
              >
                确认提交
              </button>
            </div>
          </div>
        </div>
      )}
        </>
      )}
    </div>
  );
}
