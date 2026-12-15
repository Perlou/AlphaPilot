/**
 * TanStack Query key 工厂（frontend.md §4.2）。
 */

export const qk = {
  me: () => ["auth", "me"] as const,
  runs: {
    all: ["runs"] as const,
    list: (f: Record<string, unknown> = {}) => ["runs", "list", f] as const,
    detail: (id: string) => ["runs", "detail", id] as const,
    trials: (id: string, f: Record<string, unknown> = {}) => ["runs", "trials", id, f] as const,
    report: (id: string) => ["runs", "report", id] as const,
  },
  approvals: {
    all: ["approvals"] as const,
    list: (f: Record<string, unknown> = {}) => ["approvals", "list", f] as const,
    detail: (id: string) => ["approvals", "detail", id] as const,
  },
  factors: {
    all: ["factors"] as const,
    list: (f: Record<string, unknown> = {}) => ["factors", "list", f] as const,
    detail: (id: number) => ["factors", "detail", id] as const,
  },
  backtests: {
    all: ["backtests"] as const,
    list: (f: Record<string, unknown> = {}) => ["backtests", "list", f] as const,
    detail: (id: string) => ["backtests", "detail", id] as const,
  },
  paper: {
    accounts: () => ["paper", "accounts"] as const,
    nav: (acct: string, from?: string) => ["paper", acct, "nav", from ?? ""] as const,
    positions: (acct: string, date?: string) => ["paper", acct, "positions", date ?? ""] as const,
    orders: (acct: string, date?: string) => ["paper", acct, "orders", date ?? ""] as const,
    trades: (acct: string, date?: string) => ["paper", acct, "trades", date ?? ""] as const,
    recon: (acct: string) => ["paper", acct, "recon"] as const,
    ab: () => ["paper", "ab"] as const,
    compare: (a: string, b: string, from = "") => ["paper", "compare", a, b, from] as const,
  },
  strategyVersions: () => ["strategy-versions"] as const,
  killSwitch: () => ["ops", "kill-switch"] as const,
  pipeline: (d = "") => ["pipeline", d] as const,
  alerts: (f: Record<string, unknown> = {}) => ["alerts", f] as const,
  reports: {
    list: () => ["reports", "daily"] as const,
    daily: (d: string) => ["reports", "daily", d] as const,
  },
  llmUsage: (since = "", runId = "") => ["llm", "usage", since, runId] as const,
  snapshots: () => ["snapshots"] as const,
  routing: () => ["settings", "llm-routing"] as const,
  alt: {
    summary: () => ["alt", "summary"] as const,
    documents: (f: Record<string, unknown> = {}) => ["alt", "documents", f] as const,
    dailySentiment: (f: Record<string, unknown> = {}) => ["alt", "sentiment", "daily", f] as const,
  },
  admin: {
    users: () => ["admin", "users"] as const,
    jobs: (f: Record<string, unknown> = {}) => ["admin", "jobs", f] as const,
    settings: () => ["admin", "settings"] as const,
  },
  apiKeys: () => ["me", "api-keys"] as const,
};
