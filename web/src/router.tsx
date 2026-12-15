/**
 * 前端路由表（frontend.md §3.1）。
 */

import { createBrowserRouter } from "react-router";
import { AppShell } from "./components/layout/AppShell";
import { AlertsPage } from "./features/alerts/AlertsPage";
import { AltDataPage } from "./features/alt/AltDataPage";
import { ApprovalsPage } from "./features/approvals/ApprovalsPage";
import { LoginPage } from "./features/auth/LoginPage";
import { BacktestDetailPage, BacktestsListPage } from "./features/backtests/BacktestsPage";
import { DashboardPage } from "./features/dashboard/DashboardPage";
import { FactorDetailPage, FactorsBoardPage } from "./features/factors/FactorsPage";
import { PaperPage } from "./features/paper/PaperPage";
import { RunDetailPage } from "./features/runs/RunDetailPage";
import { RunsPage } from "./features/runs/RunsPage";
import { SettingsPage } from "./features/settings/SettingsPage";

function NotFoundPage() {
  return (
    <div className="p-12 text-center text-sm text-[var(--ink-2)]">
      页面不存在 (404)
    </div>
  );
}

export const router = createBrowserRouter([
  { path: "/login", element: <LoginPage /> },
  {
    path: "/",
    element: <AppShell />,
    children: [
      { index: true, element: <DashboardPage /> },
      { path: "runs", element: <RunsPage /> },
      { path: "runs/:runId", element: <RunDetailPage /> },
      { path: "approvals", element: <ApprovalsPage /> },
      { path: "factors", element: <FactorsBoardPage /> },
      { path: "factors/:factorId", element: <FactorDetailPage /> },
      { path: "backtests", element: <BacktestsListPage /> },
      { path: "backtests/:backtestId", element: <BacktestDetailPage /> },
      { path: "paper", element: <PaperPage /> },
      { path: "paper/:acct", element: <PaperPage /> },
      { path: "alerts", element: <AlertsPage /> },
      { path: "alt", element: <AltDataPage /> },
      { path: "settings", element: <SettingsPage /> },
      { path: "*", element: <NotFoundPage /> },
    ],
  },
]);
