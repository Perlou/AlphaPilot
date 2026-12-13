/**
 * 设置与用量页：LLM 用量 / 模型路由 / 系统预算与审计校验(admin) / 个人 API Keys / 用户管理(admin) / 偏好设置（frontend.md §6.9）。
 */

import { useState, type FormEvent } from "react";
import { useSearchParams } from "react-router";
import {
  useAdminSettings,
  useAdminUsers,
  useApiKeys,
  useCreateAdminUser,
  useCreateApiKey,
  useLLMRouting,
  useLLMUsage,
  useRevokeApiKey,
  useUpdateAdminSetting,
  useVerifyAudit,
} from "../../api/queries";
import type { Role } from "../../api/types";
import { useCan } from "../../auth/useCan";
import { EChart } from "../../components/charts/EChart";
import {
  CopyButton,
  EmptyState,
  Forbidden,
  Num,
  PageHeader,
  StatTile,
} from "../../components/common/Common";
import { ROLE_LABEL, labelOf } from "../../i18n/enums";
import { formatDateTime } from "../../lib/format";
import {
  applyColorConvention,
  applyTheme,
  loadColorConvention,
  loadTheme,
  type ColorConvention,
  type ThemeMode,
} from "../../lib/preferences";

export function SettingsPage() {
  const [params, setParams] = useSearchParams();
  const tab = (params.get("tab") ?? "usage") as "usage" | "routing" | "budget" | "keys" | "users" | "prefs";
  const can = useCan();
  const isAdmin = can("admin");

  const { data: usage } = useLLMUsage();
  const { data: routing } = useLLMRouting();
  const { data: apiKeys } = useApiKeys();
  const createKey = useCreateApiKey();
  const revokeKey = useRevokeApiKey();

  const { data: adminSettings } = useAdminSettings(isAdmin && tab === "budget");
  const updateSetting = useUpdateAdminSetting();
  const verifyAudit = useVerifyAudit();
  const { data: adminUsers } = useAdminUsers(isAdmin && tab === "users");
  const createUser = useCreateAdminUser();

  const [newKeyName, setNewKeyName] = useState("");
  const [newKeySecret, setNewKeySecret] = useState<string | null>(null);
  const [newUsername, setNewUsername] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [newRole, setNewRole] = useState<Role>("researcher");
  const [theme, setTheme] = useState<ThemeMode>(loadTheme);
  const [updown, setUpdown] = useState<ColorConvention>(loadColorConvention);
  const [settingDraft, setSettingDraft] = useState<Record<string, string>>({});

  const dayMap = new Map<string, number>();
  for (const r of usage?.by_day ?? []) {
    dayMap.set(r.day, (dayMap.get(r.day) ?? 0) + r.cost_usd);
  }
  const days = Array.from(dayMap.keys()).sort();
  const usageChartOption = {
    grid: { left: 48, right: 16, top: 20, bottom: 26 },
    tooltip: { trigger: "axis" },
    xAxis: { type: "category", data: days },
    yAxis: { type: "value" },
    series: [{ name: "费用 ($)", type: "bar", data: days.map((d) => Number((dayMap.get(d) ?? 0).toFixed(4))), itemStyle: { color: "#2a78d6" } }],
  };

  const onCreateKey = async (e: FormEvent) => {
    e.preventDefault();
    if (!newKeyName.trim()) return;
    const created = await createKey.mutateAsync({ name: newKeyName.trim() });
    setNewKeySecret(created.secret ?? null);
    setNewKeyName("");
  };

  const onCreateUser = async (e: FormEvent) => {
    e.preventDefault();
    if (!newUsername.trim() || newPassword.length < 8) return;
    await createUser.mutateAsync({
      username: newUsername.trim(),
      display_name: newUsername.trim(),
      password: newPassword,
      role: newRole,
    });
    setNewUsername("");
    setNewPassword("");
  };

  const tabs = [
    { id: "usage" as const, label: "LLM 用量", adminOnly: false },
    { id: "routing" as const, label: "模型路由", adminOnly: false },
    { id: "budget" as const, label: "预算与审计", adminOnly: true },
    { id: "keys" as const, label: "API Keys", adminOnly: false },
    { id: "users" as const, label: "用户管理", adminOnly: true },
    { id: "prefs" as const, label: "偏好设置", adminOnly: false },
  ].filter((t) => !t.adminOnly || isAdmin);

  return (
    <div className="space-y-4">
      <PageHeader title="设置与用量" subtitle="LLM 费用账本、只读路由表、API 密钥管理、审计链校验与显示偏好" />

      <div className="flex flex-wrap gap-1 border-b border-[var(--border-1)]">
        {tabs.map((t) => (
          <button
            key={t.id}
            type="button"
            onClick={() => setParams({ tab: t.id })}
            className={`border-b-2 px-3.5 py-2 text-xs font-medium ${
              tab === t.id
                ? "border-slate-900 text-[var(--ink-1)] dark:border-sky-400"
                : "border-transparent text-[var(--ink-muted)]"
            }`}
          >
            {t.label}
          </button>
        ))}
      </div>

      {/* 1. LLM 用量 */}
      {tab === "usage" && (
        <div className="space-y-4">
          <div className="grid gap-3 md:grid-cols-4">
            <StatTile label="累计调用次数" value={<Num value={usage?.totals.calls} kind="int" />} />
            <StatTile label="缓存命中次数" value={<Num value={usage?.totals.cache_hits} kind="int" />} />
            <StatTile label="累计花费 (USD)" value={<Num value={usage?.totals.cost_usd} kind="usd" />} />
            <StatTile label="每日预算上限" value={<Num value={usage?.daily_usd_cap} kind="usd" />} />
          </div>
          <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4">
            <h3 className="mb-2 text-sm font-semibold">每日费用趋势</h3>
            {days.length > 0 ? <EChart option={usageChartOption} height={220} /> : <EmptyState title="暂无调用记录" />}
          </div>
        </div>
      )}

      {/* 2. 模型路由（只读） */}
      {tab === "routing" && (
        <div className="space-y-3 rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 text-xs">
          <div className="text-[var(--ink-2)]">修改模型路由与定价表请编辑 configs/llm.yaml 并重启服务。</div>
          <table className="w-full text-left">
            <thead className="border-b border-[var(--border-1)] text-[var(--ink-muted)]">
              <tr>
                <th className="py-2">角色</th>
                <th className="py-2">主模型</th>
                <th className="py-2">回退链</th>
                <th className="py-2">模式</th>
                <th className="py-2">思考模式</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border-1)]">
              {(routing?.roles ?? []).map((r) => (
                <tr key={r.role}>
                  <td className="py-2 font-mono font-semibold">{r.role}</td>
                  <td className="py-2 font-mono">{r.primary}</td>
                  <td className="py-2 font-mono text-[var(--ink-2)]">{r.fallback.join(" → ") || "—"}</td>
                  <td className="py-2">{r.mode}</td>
                  <td className="py-2">{r.thinking ? "开启" : "关闭"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* 3. 系统设置与审计校验（仅 admin） */}
      {tab === "budget" &&
        (!isAdmin ? (
          <Forbidden />
        ) : (
          <div className="space-y-4">
            <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 text-xs">
              <h3 className="mb-3 text-sm font-semibold">系统配置（If-Match 乐观锁保护）</h3>
              <div className="space-y-2.5">
                {(adminSettings?.items ?? []).map((item) => {
                  const valStr = settingDraft[item.key] ?? JSON.stringify(item.value);
                  return (
                    <div key={item.key} className="flex flex-wrap items-center justify-between gap-2 rounded-lg bg-[var(--surface-1)] p-2.5">
                      <div>
                        <div className="font-mono font-semibold">{item.key}</div>
                        <div className="text-[11px] text-[var(--ink-muted)]">version {item.version}</div>
                      </div>
                      <div className="flex items-center gap-2">
                        <input
                          type="text"
                          value={valStr}
                          onChange={(e) => setSettingDraft((p) => ({ ...p, [item.key]: e.target.value }))}
                          className="w-32 rounded border border-[var(--border-1)] bg-[var(--surface-2)] px-2 py-1 font-mono"
                        />
                        <button
                          type="button"
                          onClick={async () => {
                            const parsed: unknown = JSON.parse(valStr);
                            await updateSetting.mutateAsync({ key: item.key, value: parsed, version: item.version });
                          }}
                          className="rounded bg-slate-900 px-2.5 py-1 text-white dark:bg-sky-600"
                        >
                          保存
                        </button>
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>

            <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 text-xs">
              <div className="flex items-center justify-between">
                <div>
                  <h3 className="text-sm font-semibold">审计日志哈希链校验</h3>
                  <p className="mt-0.5 text-[var(--ink-2)]">立即执行全链 SHA-256 连续性核验。</p>
                </div>
                <button
                  type="button"
                  disabled={verifyAudit.isPending}
                  onClick={() => void verifyAudit.mutateAsync()}
                  className="rounded-lg bg-slate-900 px-3 py-1.5 text-white dark:bg-sky-600"
                >
                  {verifyAudit.isPending ? "校验中…" : "立即校验"}
                </button>
              </div>
              {verifyAudit.data && (
                <div
                  className={`mt-3 rounded-lg border p-2.5 ${
                    verifyAudit.data.ok
                      ? "border-emerald-300 bg-emerald-50 text-emerald-900"
                      : "border-red-300 bg-red-50 text-red-900"
                  }`}
                >
                  {verifyAudit.data.ok
                    ? `✓ 审计链完整：共 ${verifyAudit.data.checked_rows} 条，head_seq=${verifyAudit.data.head_seq}`
                    : `✕ 发现 ${verifyAudit.data.problems.length} 处篡改或断链！`}
                </div>
              )}
            </div>
          </div>
        ))}

      {/* 4. 个人 API Keys */}
      {tab === "keys" && (
        <div className="space-y-4 rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 text-xs">
          <form onSubmit={onCreateKey} className="flex flex-wrap gap-2">
            <input
              type="text"
              value={newKeyName}
              onChange={(e) => setNewKeyName(e.target.value)}
              placeholder="新 API Key 名称（例如 mcp-local）"
              className="w-64 rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-3 py-1.5"
            />
            <button
              type="submit"
              disabled={createKey.isPending}
              className="rounded-lg bg-slate-900 px-3.5 py-1.5 text-white dark:bg-sky-600"
            >
              创建 API Key
            </button>
          </form>

          {newKeySecret && (
            <div className="rounded-lg border border-amber-300 bg-amber-50 p-3 text-amber-950">
              <div className="font-semibold">新密钥明文（仅此一次展示，请立即保存）：</div>
              <div className="mt-1 flex items-center gap-2">
                <code className="font-mono">{newKeySecret}</code>
                <CopyButton text={newKeySecret} />
              </div>
            </div>
          )}

          <table className="w-full text-left">
            <thead className="border-b border-[var(--border-1)] text-[var(--ink-muted)]">
              <tr>
                <th className="py-2">名称</th>
                <th className="py-2">前缀</th>
                <th className="py-2">角色</th>
                <th className="py-2">创建时间</th>
                <th className="py-2">操作</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-[var(--border-1)]">
              {(apiKeys?.items ?? []).map((k) => (
                <tr key={k.id}>
                  <td className="py-2 font-medium">{k.name}</td>
                  <td className="py-2 font-mono">ap_{k.prefix}_***</td>
                  <td className="py-2">{labelOf(ROLE_LABEL, k.role)}</td>
                  <td className="py-2 text-[var(--ink-muted)]">{formatDateTime(k.created_at)}</td>
                  <td className="py-2">
                    {k.revoked_at ? (
                      <span className="text-[var(--ink-muted)]">已吊销</span>
                    ) : (
                      <button
                        type="button"
                        onClick={() => void revokeKey.mutateAsync(k.id)}
                        className="text-red-600 hover:underline"
                      >
                        吊销
                      </button>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {/* 5. 用户管理（仅 admin） */}
      {tab === "users" &&
        (!isAdmin ? (
          <Forbidden />
        ) : (
          <div className="space-y-4 rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 text-xs">
            <form onSubmit={onCreateUser} className="flex flex-wrap gap-2">
              <input
                type="text"
                value={newUsername}
                onChange={(e) => setNewUsername(e.target.value)}
                placeholder="用户名"
                className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5"
              />
              <input
                type="password"
                value={newPassword}
                onChange={(e) => setNewPassword(e.target.value)}
                placeholder="初始密码（≥8位）"
                className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5"
              />
              <select
                value={newRole}
                onChange={(e) => setNewRole(e.target.value as Role)}
                className="rounded-lg border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1.5"
              >
                <option value="researcher">研究员</option>
                <option value="approver">审批人</option>
                <option value="admin">管理员</option>
              </select>
              <button type="submit" className="rounded-lg bg-slate-900 px-3 py-1.5 text-white dark:bg-sky-600">
                创建用户
              </button>
            </form>

            <table className="w-full text-left">
              <thead className="border-b border-[var(--border-1)] text-[var(--ink-muted)]">
                <tr>
                  <th className="py-2">用户名</th>
                  <th className="py-2">角色</th>
                  <th className="py-2">状态</th>
                  <th className="py-2">创建时间</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-1)]">
                {(adminUsers?.items ?? []).map((u) => (
                  <tr key={u.id}>
                    <td className="py-2 font-mono">{u.username}</td>
                    <td className="py-2">{labelOf(ROLE_LABEL, u.role)}</td>
                    <td className="py-2">{u.is_active ? "启用" : "禁用"}</td>
                    <td className="py-2 text-[var(--ink-muted)]">{formatDateTime(u.created_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        ))}

      {/* 6. 偏好设置 */}
      {tab === "prefs" && (
        <div className="space-y-4 rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 text-xs">
          <div className="flex items-center justify-between">
            <div>
              <div className="font-semibold">界面主题</div>
              <div className="text-[var(--ink-muted)]">支持浅色与深色模式，保存在本地浏览器</div>
            </div>
            <div className="flex gap-2">
              {(["light", "dark"] as const).map((m) => (
                <button
                  key={m}
                  type="button"
                  onClick={() => {
                    setTheme(m);
                    applyTheme(m);
                  }}
                  className={`rounded-lg px-3 py-1.5 ${
                    theme === m ? "bg-slate-900 text-white dark:bg-sky-600" : "border border-[var(--border-1)]"
                  }`}
                >
                  {m === "light" ? "浅色" : "深色"}
                </button>
              ))}
            </div>
          </div>

          <div className="flex items-center justify-between border-t border-[var(--border-1)] pt-4">
            <div>
              <div className="font-semibold">涨跌配色习惯</div>
              <div className="text-[var(--ink-muted)]">所有涨跌均同时搭配 ▲/▼ 与正负号，保障色觉无障碍</div>
            </div>
            <div className="flex gap-2">
              {(["cn", "intl"] as const).map((c) => (
                <button
                  key={c}
                  type="button"
                  onClick={() => {
                    setUpdown(c);
                    applyColorConvention(c);
                  }}
                  className={`rounded-lg px-3 py-1.5 ${
                    updown === c ? "bg-slate-900 text-white dark:bg-sky-600" : "border border-[var(--border-1)]"
                  }`}
                >
                  {c === "cn" ? "A 股（红涨绿跌）" : "国际（绿涨红跌）"}
                </button>
              ))}
            </div>
          </div>
        </div>
      )}
    </div>
  );
}
