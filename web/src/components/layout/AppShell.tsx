/**
 * 应用主框架布局：可折叠侧边栏 + 顶栏（KillSwitchPill、PendingBadge、用户菜单）+ 全局安全横幅（frontend.md §3.2）。
 */

import {
  Activity,
  AlertTriangle,
  BarChart3,
  Bell,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  FlaskConical,
  LayoutDashboard,
  Layers,
  LogOut,
  Moon,
  Newspaper,
  Settings,
  Sun,
  Wallet,
} from "lucide-react";
import { useState } from "react";
import { Link, NavLink, Navigate, Outlet, useLocation, useNavigate } from "react-router";
import { useKillSwitch, useLogout, useMe } from "../../api/queries";
import { NotificationsProvider, useNotifications } from "../../api/sse/useNotifications";
import { ROLE_LABEL, labelOf } from "../../i18n/enums";
import {
  applyTheme,
  loadSidebarCollapsed,
  loadTheme,
  saveSidebarCollapsed,
  type ThemeMode,
} from "../../lib/preferences";
import { IntegrityBanner } from "../common/Common";

const NAV_ITEMS = [
  { to: "/", label: "总览", icon: LayoutDashboard, end: true },
  { to: "/runs", label: "研究任务", icon: FlaskConical, end: false },
  { to: "/approvals", label: "审批中心", icon: CheckCircle2, end: false, badgeKey: "approvals" as const },
  { to: "/factors", label: "因子库", icon: Layers, end: false },
  { to: "/backtests", label: "回测", icon: BarChart3, end: false },
  { to: "/paper", label: "模拟盘", icon: Wallet, end: false },
  { to: "/alerts", label: "告警与日报", icon: AlertTriangle, end: false, badgeKey: "alerts" as const },
  { to: "/alt", label: "另类数据", icon: Newspaper, end: false },
  { to: "/settings", label: "设置与用量", icon: Settings, end: false },
];

function ShellInner() {
  const { data: me } = useMe();
  const { data: killSwitch } = useKillSwitch();
  const notif = useNotifications();
  const logout = useLogout();
  const navigate = useNavigate();
  const location = useLocation();

  const [collapsed, setCollapsed] = useState(loadSidebarCollapsed);
  const [theme, setTheme] = useState<ThemeMode>(loadTheme);

  const toggleSidebar = () => {
    const next = !collapsed;
    setCollapsed(next);
    saveSidebarCollapsed(next);
  };

  const toggleTheme = () => {
    const next: ThemeMode = theme === "dark" ? "light" : "dark";
    setTheme(next);
    applyTheme(next);
  };

  const ksEngaged = Boolean(killSwitch?.engaged || notif.kill_switch_engaged);

  return (
    <div className="flex min-h-screen bg-[var(--surface-0)] text-[var(--ink-1)]">
      {/* 侧边栏 */}
      <aside
        className={`flex shrink-0 flex-col border-r border-[var(--border-1)] bg-[var(--surface-2)] transition-all ${
          collapsed ? "w-16" : "w-60"
        }`}
      >
        <div className="flex h-14 items-center justify-between border-b border-[var(--border-1)] px-3">
          <Link to="/" className="flex items-center gap-2 font-semibold tracking-tight">
            <span className="flex h-7 w-7 items-center justify-center rounded-lg bg-slate-900 text-xs font-bold text-sky-400">
              AP
            </span>
            {!collapsed && <span>AlphaPilot</span>}
          </Link>
          <button
            type="button"
            aria-label={collapsed ? "展开侧边栏" : "折叠侧边栏"}
            onClick={toggleSidebar}
            className="rounded p-1 text-[var(--ink-muted)] hover:bg-[var(--surface-0)] hover:text-[var(--ink-1)]"
          >
            {collapsed ? <ChevronRight className="h-4 w-4" /> : <ChevronLeft className="h-4 w-4" />}
          </button>
        </div>

        <nav className="flex-1 space-y-1 p-2" aria-label="主导航">
          {NAV_ITEMS.map((item) => {
            const Icon = item.icon;
            const badgeCount =
              item.badgeKey === "approvals"
                ? notif.pending_approvals
                : item.badgeKey === "alerts"
                  ? notif.open_alerts
                  : 0;
            return (
              <NavLink
                key={item.to}
                to={item.to}
                end={item.end}
                className={({ isActive }) =>
                  `flex items-center justify-between rounded-lg px-2.5 py-2 text-sm font-medium transition-colors ${
                    isActive
                      ? "bg-slate-900 text-white dark:bg-sky-600"
                      : "text-[var(--ink-2)] hover:bg-[var(--surface-0)] hover:text-[var(--ink-1)]"
                  }`
                }
              >
                <span className="flex items-center gap-2.5">
                  <Icon className="h-4 w-4 shrink-0" />
                  {!collapsed && <span>{item.label}</span>}
                </span>
                {!collapsed && badgeCount > 0 && (
                  <span className="rounded-full bg-amber-500 px-1.5 py-0.5 text-[11px] font-semibold text-white tabular-nums">
                    {badgeCount}
                  </span>
                )}
              </NavLink>
            );
          })}
        </nav>

        <div className="border-t border-[var(--border-1)] p-2">
          <button
            type="button"
            onClick={toggleTheme}
            className="flex w-full items-center justify-center gap-2 rounded-lg px-2.5 py-2 text-xs text-[var(--ink-2)] hover:bg-[var(--surface-0)]"
          >
            {theme === "dark" ? <Sun className="h-4 w-4" /> : <Moon className="h-4 w-4" />}
            {!collapsed && <span>{theme === "dark" ? "切换浅色" : "切换深色"} · v0.1</span>}
          </button>
        </div>
      </aside>

      {/* 右侧主区域 */}
      <div className="flex min-w-0 flex-1 flex-col">
        <header className="flex h-14 items-center justify-between border-b border-[var(--border-1)] bg-[var(--surface-2)] px-5">
          <div className="flex items-center gap-2 text-xs text-[var(--ink-muted)]">
            <Activity className="h-3.5 w-3.5" />
            <span className="font-mono">{location.pathname}</span>
          </div>

          <div className="flex items-center gap-3">
            {/* KillSwitchPill */}
            <Link
              to="/paper"
              className={`inline-flex items-center gap-1.5 rounded-full px-2.5 py-1 text-xs font-medium ${
                ksEngaged
                  ? "bg-red-600 text-white"
                  : "border border-emerald-200 bg-emerald-50 text-emerald-800"
              }`}
            >
              <span className={`h-2 w-2 rounded-full ${ksEngaged ? "bg-white" : "bg-emerald-500"}`} />
              <span>{ksEngaged ? "交易已暂停" : "交易正常"}</span>
            </Link>

            {/* PendingBadge */}
            <Link
              to="/approvals"
              className="inline-flex items-center gap-1.5 rounded-full border border-[var(--border-1)] bg-[var(--surface-1)] px-2.5 py-1 text-xs font-medium text-[var(--ink-1)] hover:bg-[var(--surface-0)]"
            >
              <Bell className="h-3.5 w-3.5 text-amber-500" />
              <span>审批</span>
              <span className="tabular-nums font-semibold">{notif.pending_approvals}</span>
            </Link>

            {/* 用户信息与注销 */}
            {me && (
              <div className="flex items-center gap-2 border-l border-[var(--border-1)] pl-3 text-xs">
                <div className="text-right">
                  <div className="font-medium text-[var(--ink-1)]">{me.display_name}</div>
                  <div className="text-[11px] text-[var(--ink-muted)]">{labelOf(ROLE_LABEL, me.role)}</div>
                </div>
                <button
                  type="button"
                  title="退出登录"
                  aria-label="退出登录"
                  onClick={async () => {
                    await logout.mutateAsync();
                    navigate("/login", { replace: true });
                  }}
                  className="rounded-lg border border-[var(--border-1)] p-1.5 text-[var(--ink-2)] hover:bg-[var(--surface-0)]"
                >
                  <LogOut className="h-3.5 w-3.5" />
                </button>
              </div>
            )}
          </div>
        </header>

        {ksEngaged && (
          <div className="px-5 pt-3">
            <IntegrityBanner
              kind="kill_switch"
              message={`交易已暂停：${killSwitch?.reason ?? "已触发风控 Kill-switch"}`}
              details={killSwitch?.engaged_by ? `触发者：${killSwitch.engaged_by}` : undefined}
            />
          </div>
        )}

        <main className="flex-1 p-5">
          <Outlet />
        </main>
      </div>
    </div>
  );
}

export function AppShell() {
  const { data: me, isLoading, isError } = useMe();
  const location = useLocation();

  if (isLoading) {
    return (
      <div className="flex min-h-screen items-center justify-center bg-[var(--surface-0)] text-sm text-[var(--ink-2)]">
        正在验证会话…
      </div>
    );
  }
  if (isError || !me) {
    const next = encodeURIComponent(location.pathname + location.search);
    return <Navigate to={`/login?next=${next}`} replace />;
  }

  return (
    <NotificationsProvider enabled={Boolean(me)}>
      <ShellInner />
    </NotificationsProvider>
  );
}
