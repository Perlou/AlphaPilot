/**
 * TanStack Query hooks 集中封装（组件禁止直接调用 fetch；frontend.md §2 & §4.2）。
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { apiRequest } from "./client";
import { qk } from "./keys";
import type {
  AdminUserOut,
  AlertOut,
  AltDailySentimentPoint,
  AltDocType,
  AltDocumentOut,
  AltRagSearchOut,
  AltSummaryOut,
  ApiKeyOut,
  ApprovalOut,
  BacktestOut,
  DailyReportOut,
  DailyReportSummary,
  FactorOut,
  KillSwitchOut,
  LLMUsageOut,
  MeResponse,
  PaperAbCompareOut,
  PaperAbExperimentOut,
  PaperAccountOut,
  Role,
  RunOut,
  RunReportOut,
  SettingItemOut,
  SnapshotOut,
  SplitOut,
  StrategyVersionOut,
  TrialOut,
} from "./types";

export function useMe() {
  return useQuery({
    queryKey: qk.me(),
    queryFn: () => apiRequest<MeResponse>("/api/v1/me"),
    retry: false,
    staleTime: 60_000,
  });
}

export function useLogin() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { username: string; password: string }) =>
      apiRequest<{ user: MeResponse; csrf_token: string }>("/api/v1/auth/login", {
        method: "POST",
        body: JSON.stringify(body),
      }),
    onSuccess: async () => {
      await qc.invalidateQueries({ queryKey: qk.me() });
    },
  });
}

export function useLogout() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: () => apiRequest<{ status: string }>("/api/v1/auth/logout", { method: "POST" }),
    onSettled: () => {
      qc.clear();
    },
  });
}

export function useSnapshots() {
  return useQuery({
    queryKey: qk.snapshots(),
    queryFn: () => apiRequest<{ snapshots: SnapshotOut[]; splits: SplitOut[] }>("/api/v1/snapshots"),
    staleTime: 300_000,
  });
}

export function useLLMRouting() {
  return useQuery({
    queryKey: qk.routing(),
    queryFn: () =>
      apiRequest<{
        models: Array<{ ref: string; provider: string; model: string; knowledge_cutoff: string | null }>;
        roles: Array<{ role: string; primary: string; fallback: string[]; mode: string; thinking: boolean }>;
      }>("/api/v1/settings/llm-routing"),
    staleTime: 300_000,
  });
}

export function useRuns(params: { status?: string; limit?: number; cursor?: string } = {}) {
  const qs = new URLSearchParams();
  if (params.status) qs.set("status", params.status);
  if (params.limit) qs.set("limit", String(params.limit));
  if (params.cursor) qs.set("cursor", params.cursor);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return useQuery({
    queryKey: qk.runs.list(params),
    queryFn: () => apiRequest<{ items: RunOut[]; next_cursor: string | null }>(`/api/v1/runs${suffix}`),
    staleTime: 15_000,
  });
}

export function useRunDetail(runId: string) {
  return useQuery({
    queryKey: qk.runs.detail(runId),
    queryFn: () => apiRequest<RunOut>(`/api/v1/runs/${encodeURIComponent(runId)}`),
    enabled: Boolean(runId),
    staleTime: 10_000,
  });
}

export function useRunTrials(runId: string) {
  return useQuery({
    queryKey: qk.runs.trials(runId),
    queryFn: () =>
      apiRequest<{ items: TrialOut[]; redacted: boolean }>(`/api/v1/runs/${encodeURIComponent(runId)}/trials`),
    enabled: Boolean(runId),
    staleTime: 15_000,
  });
}

export function useRunReport(runId: string) {
  return useQuery({
    queryKey: qk.runs.report(runId),
    queryFn: () => apiRequest<RunReportOut>(`/api/v1/runs/${encodeURIComponent(runId)}/report`),
    enabled: Boolean(runId),
    retry: false,
    staleTime: 30_000,
  });
}

export function useCreateRun() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: {
      body: {
        goal: string;
        snapshot_id?: string;
        split_id?: string;
        max_trials: number;
        max_llm_usd: number;
        horizon: number;
        sample_every: number;
        holdout_limit: number;
        llm_overrides?: Record<string, string>;
      };
      idempotencyKey: string;
    }) =>
      apiRequest<RunOut>("/api/v1/runs", {
        method: "POST",
        body: JSON.stringify(vars.body),
        idempotencyKey: vars.idempotencyKey,
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: qk.runs.all });
    },
  });
}

export function useCancelRun(runId: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (reason: string) =>
      apiRequest<RunOut>(`/api/v1/runs/${encodeURIComponent(runId)}/cancel`, {
        method: "POST",
        body: JSON.stringify({ reason }),
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: qk.runs.detail(runId) });
      void qc.invalidateQueries({ queryKey: qk.runs.all });
      void qc.invalidateQueries({ queryKey: qk.approvals.all });
    },
  });
}

export function useApprovals(params: { status?: string; kind?: string; limit?: number } = {}) {
  const qs = new URLSearchParams();
  if (params.status) qs.set("status", params.status);
  if (params.kind) qs.set("kind", params.kind);
  if (params.limit) qs.set("limit", String(params.limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return useQuery({
    queryKey: qk.approvals.list(params),
    queryFn: () => apiRequest<{ items: ApprovalOut[]; next_cursor: string | null }>(`/api/v1/approvals${suffix}`),
    staleTime: 10_000,
  });
}

export function useApprovalDetail(approvalId: string | null) {
  return useQuery({
    queryKey: qk.approvals.detail(approvalId ?? ""),
    queryFn: () => apiRequest<ApprovalOut>(`/api/v1/approvals/${encodeURIComponent(approvalId ?? "")}`),
    enabled: Boolean(approvalId),
    staleTime: 5_000,
  });
}

export function useDecideApproval() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: {
      approvalId: string;
      version: number;
      idempotencyKey: string;
      decision: "approve" | "reject";
      reason: string;
      selected_candidate_keys: string[];
      names?: Record<string, string>;
    }) =>
      apiRequest<ApprovalOut>(`/api/v1/approvals/${encodeURIComponent(vars.approvalId)}/decision`, {
        method: "POST",
        ifMatch: `"${vars.version}"`,
        idempotencyKey: vars.idempotencyKey,
        body: JSON.stringify({
          decision: vars.decision,
          reason: vars.reason,
          selected_candidate_keys: vars.selected_candidate_keys,
          names: vars.names ?? {},
        }),
      }),
    onSuccess: (data) => {
      void qc.invalidateQueries({ queryKey: qk.approvals.all });
      void qc.invalidateQueries({ queryKey: qk.approvals.detail(data.id) });
      if (data.subject.type === "run") {
        void qc.invalidateQueries({ queryKey: qk.runs.detail(data.subject.id) });
        void qc.invalidateQueries({ queryKey: qk.runs.all });
      }
      if (data.kind === "register" || data.kind === "promote" || data.kind === "retire") {
        void qc.invalidateQueries({ queryKey: qk.factors.all });
      }
      if (data.action === "release_kill_switch") {
        void qc.invalidateQueries({ queryKey: qk.killSwitch() });
      }
    },
  });
}

export function useFactors(params: { status?: string; kind?: string } = {}) {
  const qs = new URLSearchParams();
  if (params.status) qs.set("status", params.status);
  if (params.kind) qs.set("kind", params.kind);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return useQuery({
    queryKey: qk.factors.list(params),
    queryFn: () => apiRequest<{ items: FactorOut[] }>(`/api/v1/factors${suffix}`),
    staleTime: 20_000,
  });
}

export function useFactorDetail(factorId: number) {
  return useQuery({
    queryKey: qk.factors.detail(factorId),
    queryFn: () => apiRequest<FactorOut>(`/api/v1/factors/${factorId}`),
    enabled: Number.isFinite(factorId) && factorId > 0,
    staleTime: 20_000,
  });
}

export function useFactorAction() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { factorId: number; action: "promote" | "retire"; rationale: string; idempotencyKey: string }) =>
      apiRequest<{ approval_id: string; kind: string; status: string }>(
        `/api/v1/factors/${vars.factorId}/${vars.action}`,
        {
          method: "POST",
          idempotencyKey: vars.idempotencyKey,
          body: JSON.stringify({ rationale: vars.rationale }),
        },
      ),
    onSuccess: (_data, vars) => {
      void qc.invalidateQueries({ queryKey: qk.factors.all });
      void qc.invalidateQueries({ queryKey: qk.factors.detail(vars.factorId) });
      void qc.invalidateQueries({ queryKey: qk.approvals.all });
    },
  });
}

export function useBacktests(params: { run_id?: string; window?: string } = {}) {
  const qs = new URLSearchParams();
  if (params.run_id) qs.set("run_id", params.run_id);
  if (params.window) qs.set("window", params.window);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return useQuery({
    queryKey: qk.backtests.list(params),
    queryFn: () => apiRequest<{ items: BacktestOut[] }>(`/api/v1/backtests${suffix}`),
    staleTime: 30_000,
  });
}

export function useBacktestDetail(backtestId: string) {
  return useQuery({
    queryKey: qk.backtests.detail(backtestId),
    queryFn: () => apiRequest<BacktestOut>(`/api/v1/backtests/${encodeURIComponent(backtestId)}`),
    enabled: Boolean(backtestId),
    staleTime: 30_000,
  });
}

export function useKillSwitch() {
  return useQuery({
    queryKey: qk.killSwitch(),
    queryFn: () => apiRequest<KillSwitchOut>("/api/v1/ops/kill-switch"),
    staleTime: 15_000,
  });
}

export function useEngageKillSwitch() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (reason: string) =>
      apiRequest<KillSwitchOut>("/api/v1/ops/kill-switch/engage", {
        method: "POST",
        body: JSON.stringify({ scope: "global", reason }),
      }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: qk.killSwitch() }),
  });
}

export function useRequestReleaseKillSwitch() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (reason: string) =>
      apiRequest<{ approval_id: string }>("/api/v1/ops/kill-switch/release-request", {
        method: "POST",
        body: JSON.stringify({ scope: "global", reason }),
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: qk.killSwitch() });
      void qc.invalidateQueries({ queryKey: qk.approvals.all });
    },
  });
}

export function usePipelineRuns() {
  return useQuery({
    queryKey: qk.pipeline(),
    queryFn: () =>
      apiRequest<{
        items: Array<{
          id: string;
          account_id: string;
          trade_date: string;
          status: string;
          steps: Array<{ step?: string; status?: string }>;
          error: Record<string, unknown> | null;
        }>;
      }>("/api/v1/pipeline/runs?limit=5"),
    staleTime: 30_000,
  });
}

export function usePaperAccounts() {
  return useQuery({
    queryKey: qk.paper.accounts(),
    queryFn: () => apiRequest<{ items: PaperAccountOut[] }>("/api/v1/paper/accounts"),
    staleTime: 30_000,
  });
}

export function useStrategyVersions() {
  return useQuery({
    queryKey: qk.strategyVersions(),
    queryFn: () => apiRequest<{ items: StrategyVersionOut[] }>("/api/v1/strategy-versions"),
    staleTime: 60_000,
  });
}

export function usePaperAbExperiments() {
  return useQuery({
    queryKey: qk.paper.ab(),
    queryFn: () => apiRequest<{ items: PaperAbExperimentOut[] }>("/api/v1/paper/ab"),
    staleTime: 30_000,
  });
}

export function useCreatePaperAbExperiment() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: {
      name: string;
      champion_sv_id: string;
      challenger_sv_id: string;
      mode?: "forward" | "replay";
      initial_cash?: number;
      notes?: string;
    }) =>
      apiRequest<PaperAbExperimentOut>("/api/v1/paper/ab", {
        method: "POST",
        body: JSON.stringify(body),
      }),
    onSuccess: () => {
      void qc.invalidateQueries({ queryKey: qk.paper.ab() });
      void qc.invalidateQueries({ queryKey: qk.paper.accounts() });
    },
  });
}

export function usePaperCompare(accountA: string, accountB: string, from = "") {
  const qs = new URLSearchParams({ a: accountA, b: accountB });
  if (from.trim()) qs.set("from", from.trim());
  return useQuery({
    queryKey: qk.paper.compare(accountA, accountB, from),
    queryFn: () => apiRequest<PaperAbCompareOut>(`/api/v1/paper/compare?${qs.toString()}`),
    enabled: Boolean(accountA && accountB && accountA !== accountB),
    staleTime: 30_000,
  });
}

export function usePaperNav(acct: string) {
  return useQuery({
    queryKey: qk.paper.nav(acct),
    queryFn: () =>
      apiRequest<{
        account_id: string;
        items: Array<{
          trade_date: string;
          equity: number;
          nav: number;
          bench_nav: number | null;
          daily_ret: number | null;
          reconciled: boolean;
        }>;
      }>(`/api/v1/paper/${encodeURIComponent(acct)}/nav`),
    enabled: Boolean(acct),
    staleTime: 30_000,
  });
}

export function usePaperPositions(acct: string) {
  return useQuery({
    queryKey: qk.paper.positions(acct),
    queryFn: () =>
      apiRequest<{
        account_id: string;
        trade_date: string | null;
        items: Array<{
          symbol: string;
          volume: number;
          yd_volume: number;
          avg_price: number;
          close_price: number | null;
          market_value: number | null;
          realized_pnl: number;
        }>;
      }>(`/api/v1/paper/${encodeURIComponent(acct)}/positions`),
    enabled: Boolean(acct),
    staleTime: 30_000,
  });
}

export function usePaperOrders(acct: string) {
  return useQuery({
    queryKey: qk.paper.orders(acct),
    queryFn: () =>
      apiRequest<{
        items: Array<{
          id: number;
          client_order_id: string;
          trade_date: string;
          symbol: string;
          direction: string;
          price: number;
          volume: number;
          traded: number;
          status: string;
          reason: string;
        }>;
      }>(`/api/v1/paper/${encodeURIComponent(acct)}/orders`),
    enabled: Boolean(acct),
    staleTime: 30_000,
  });
}

export function usePaperTrades(acct: string) {
  return useQuery({
    queryKey: qk.paper.trades(acct),
    queryFn: () =>
      apiRequest<{
        items: Array<{
          id: number;
          trade_id: string;
          trade_date: string;
          symbol: string;
          direction: string;
          price: number;
          volume: number;
          fee: number;
          ts: string;
        }>;
      }>(`/api/v1/paper/${encodeURIComponent(acct)}/trades`),
    enabled: Boolean(acct),
    staleTime: 30_000,
  });
}

export function usePaperRecon(acct: string) {
  return useQuery({
    queryKey: qk.paper.recon(acct),
    queryFn: () =>
      apiRequest<{ account_id: string; status: string; trade_date: string | null; diffs: unknown[] }>(
        `/api/v1/paper/${encodeURIComponent(acct)}/reconciliation`,
      ),
    enabled: Boolean(acct),
    staleTime: 30_000,
  });
}

export function useAlerts(params: { status?: string; severity?: string; limit?: number } = {}) {
  const qs = new URLSearchParams();
  if (params.status) qs.set("status", params.status);
  if (params.severity) qs.set("severity", params.severity);
  if (params.limit) qs.set("limit", String(params.limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return useQuery({
    queryKey: qk.alerts(params),
    queryFn: () => apiRequest<{ items: AlertOut[] }>(`/api/v1/alerts${suffix}`),
    staleTime: 15_000,
  });
}

export function useAckAlert() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (alertId: number) =>
      apiRequest<{ id: number; status: string }>(`/api/v1/alerts/${alertId}/ack`, { method: "POST" }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: ["alerts"] }),
  });
}

export function useDailyReports() {
  return useQuery({
    queryKey: qk.reports.list(),
    queryFn: () => apiRequest<{ items: DailyReportSummary[] }>("/api/v1/reports/daily"),
    staleTime: 60_000,
  });
}

export function useDailyReport(tradeDate: string | null) {
  return useQuery({
    queryKey: qk.reports.daily(tradeDate ?? ""),
    queryFn: () => apiRequest<DailyReportOut>(`/api/v1/reports/daily/${encodeURIComponent(tradeDate ?? "")}`),
    enabled: Boolean(tradeDate),
    staleTime: 60_000,
  });
}

export function useLLMUsage(since?: string, runId?: string) {
  const qs = new URLSearchParams();
  if (since) qs.set("since", since);
  if (runId) qs.set("run_id", runId);
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return useQuery({
    queryKey: qk.llmUsage(since, runId),
    queryFn: () => apiRequest<LLMUsageOut>(`/api/v1/llm/usage${suffix}`),
    staleTime: 30_000,
  });
}

export function useApiKeys() {
  return useQuery({
    queryKey: qk.apiKeys(),
    queryFn: () => apiRequest<{ items: ApiKeyOut[] }>("/api/v1/me/api-keys"),
    staleTime: 30_000,
  });
}

export function useCreateApiKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { name: string; role?: Role; scopes?: string[]; daily_trial_cap?: number }) =>
      apiRequest<ApiKeyOut>("/api/v1/me/api-keys", { method: "POST", body: JSON.stringify(body) }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: qk.apiKeys() }),
  });
}

export function useRevokeApiKey() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (keyId: number) => apiRequest<void>(`/api/v1/me/api-keys/${keyId}`, { method: "DELETE" }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: qk.apiKeys() }),
  });
}

export function useAdminSettings(enabled: boolean) {
  return useQuery({
    queryKey: qk.admin.settings(),
    queryFn: () => apiRequest<{ items: SettingItemOut[] }>("/api/v1/admin/settings"),
    enabled,
    staleTime: 30_000,
  });
}

export function useUpdateAdminSetting() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (vars: { key: string; value: unknown; version: number }) =>
      apiRequest<SettingItemOut>(`/api/v1/admin/settings/${encodeURIComponent(vars.key)}`, {
        method: "PATCH",
        ifMatch: `"${vars.version}"`,
        body: JSON.stringify({ value: vars.value }),
      }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: qk.admin.settings() }),
  });
}

export function useAdminUsers(enabled: boolean) {
  return useQuery({
    queryKey: qk.admin.users(),
    queryFn: () => apiRequest<{ items: AdminUserOut[] }>("/api/v1/admin/users"),
    enabled,
    staleTime: 30_000,
  });
}

export function useCreateAdminUser() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (body: { username: string; display_name: string; password: string; role: Role }) =>
      apiRequest<AdminUserOut>("/api/v1/admin/users", { method: "POST", body: JSON.stringify(body) }),
    onSuccess: () => void qc.invalidateQueries({ queryKey: qk.admin.users() }),
  });
}

export function useVerifyAudit() {
  return useMutation({
    mutationFn: () =>
      apiRequest<{ ok: boolean; checked_rows: number; head_seq: number; head_hash: string | null; problems: unknown[] }>(
        "/api/v1/admin/audit/verify",
        { method: "POST" },
      ),
  });
}

export function useAltSummary() {
  return useQuery({
    queryKey: qk.alt.summary(),
    queryFn: () => apiRequest<AltSummaryOut>("/api/v1/alt/summary"),
    staleTime: 30_000,
  });
}

export function useAltDocuments(params: {
  doc_type?: AltDocType | "";
  symbol?: string;
  scorer_id?: string;
  limit?: number;
} = {}) {
  const qs = new URLSearchParams();
  if (params.doc_type) qs.set("doc_type", params.doc_type);
  if (params.symbol?.trim()) qs.set("symbol", params.symbol.trim());
  if (params.scorer_id) qs.set("scorer_id", params.scorer_id);
  if (params.limit) qs.set("limit", String(params.limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return useQuery({
    queryKey: qk.alt.documents(params),
    queryFn: () => apiRequest<{ scorer_id: string; items: AltDocumentOut[] }>(`/api/v1/alt/documents${suffix}`),
    staleTime: 15_000,
  });
}

export function useAltDailySentiment(params: { scorer_id?: string; symbol?: string; limit?: number } = {}) {
  const qs = new URLSearchParams();
  if (params.scorer_id) qs.set("scorer_id", params.scorer_id);
  if (params.symbol?.trim()) qs.set("symbol", params.symbol.trim());
  if (params.limit) qs.set("limit", String(params.limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return useQuery({
    queryKey: qk.alt.dailySentiment(params),
    queryFn: () =>
      apiRequest<{ scorer_id: string; symbol: string | null; items: AltDailySentimentPoint[] }>(
        `/api/v1/alt/sentiment/daily${suffix}`,
      ),
    staleTime: 30_000,
  });
}

export function useAltRagSearch() {
  return useMutation({
    mutationFn: (body: {
      query: string;
      as_of?: string | null;
      symbol?: string | null;
      doc_types?: AltDocType[];
      top_k?: number;
    }) =>
      apiRequest<AltRagSearchOut>("/api/v1/alt/rag/search", {
        method: "POST",
        body: JSON.stringify(body),
      }),
  });
}
