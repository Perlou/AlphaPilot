/**
 * 前端强类型领域 DTO（与后端 OpenAPI 契约完全对齐）。
 */

export type Role = "researcher" | "approver" | "admin";

export interface MeResponse {
  id: string;
  username: string;
  display_name: string;
  role: Role;
  auth_kind: "jwt" | "api_key";
  scopes: string[];
}

export interface RunBudget {
  max_trials: number;
  trials_used: number;
  post_gate_trials_used: number;
  post_gate_trials_max: number;
  max_llm_usd: number;
  llm_cost_usd: number;
}

export interface RunOut {
  id: string;
  kind: "research" | "interactive";
  goal: string;
  status: "queued" | "running" | "awaiting_approval" | "completed" | "failed" | "cancelled";
  outcome: string | null;
  thread_id: string | null;
  snapshot_id: string;
  split_id: string;
  cfg: Record<string, unknown>;
  budget: RunBudget;
  created_by: string;
  actor: string;
  cancel_requested: boolean;
  version: number;
  error: Record<string, unknown> | null;
  manifest: Record<string, unknown> | null;
  created_at: string;
  started_at: string | null;
  finished_at: string | null;
  updated_at: string;
}

export interface TrialOut {
  id: number;
  run_id: string;
  tool: string;
  window: "IS" | "HOLDOUT" | "RESERVED";
  expr: string;
  canonical_hash: string | null;
  snapshot_id: string;
  split_id: string;
  holdout_window_id: string | null;
  status: "ok" | "error";
  ic: number | null;
  icir: number | null;
  t_stat: number | null;
  p_value: number | null;
  n_periods: number | null;
  ic_h1: number | null;
  ic_h2: number | null;
  coverage: number | null;
  lookahead_ok: boolean | null;
  max_corr: number | null;
  max_corr_with: string | null;
  turnover: number | null;
  sr: number | null;
  evidence_level: "IS" | "PSEUDO_OOS" | "TRUE_OOS";
  contamination: string | null;
  created_at: string;
}

export interface RunReportOut {
  run_id: string;
  markdown_template: string;
  markdown_rendered: string;
  facts: Record<string, unknown>;
  faithfulness_passed: boolean;
  faithfulness_issues: unknown[];
  rewrites: number;
  created_at: string;
  updated_at: string;
}

export interface ApprovalItemOut {
  item_no: number;
  trial_id: number | null;
  factor_id: number | null;
  canonical_hash: string;
  candidate_key: string;
  hard_fail: boolean;
  hard_fail_reasons: string[];
  selected: boolean | null;
}

export interface ApprovalViewer {
  can_decide: boolean;
  can_approve: boolean;
  is_self: boolean;
  can_self_approve: boolean;
  block_reasons: string[];
}

export interface ApprovalOut {
  id: string;
  kind: "holdout" | "register" | "promote" | "retire" | "ops_action";
  status: "pending" | "approved" | "rejected" | "expired";
  subject: { type: string; id: string };
  gate: string | null;
  round: number;
  action: string | null;
  payload: Record<string, unknown>;
  decision: Record<string, unknown> | null;
  reason: string | null;
  requested_by: string;
  requested_at: string;
  decided_by: string | null;
  decided_at: string | null;
  self_approved: boolean | null;
  expires_at: string;
  version: number;
  items?: ApprovalItemOut[];
  viewer?: ApprovalViewer;
}

export interface FactorEventOut {
  id: number;
  event: string;
  from_status: string | null;
  to_status: string;
  approval_id: string | null;
  actor: string;
  reason: string | null;
  created_at: string;
}

export interface FactorOut {
  id: number;
  name: string;
  kind: "builtin" | "dsl";
  expr: string | null;
  canonical_hash: string | null;
  family: string | null;
  description: string;
  status: "draft" | "candidate" | "approved" | "production" | "retired" | "rejected";
  origin_run_id: string | null;
  origin_trial_id: number | null;
  holdout_trial_id: number | null;
  snapshot_id: string | null;
  is_synthetic: boolean;
  approved_at: string | null;
  production_at: string | null;
  retired_at: string | null;
  version: number;
  created_by: string;
  created_at: string;
  updated_at: string;
  events?: FactorEventOut[];
}

export interface BacktestOut {
  id: string;
  kind: string;
  run_id: string | null;
  trial_id: number | null;
  window: string;
  snapshot_id: string;
  config: Record<string, unknown>;
  metrics: Record<string, unknown>;
  nav_path: string;
  evidence_level: "IS" | "PSEUDO_OOS" | "TRUE_OOS";
  is_synthetic: boolean;
  created_by: string;
  created_at: string;
}

export interface SnapshotOut {
  id: string;
  universe_id: string;
  n_symbols: number;
  date_min: string;
  date_max: string;
  as_of: string;
  is_synthetic: boolean;
  known_biases: Array<{ code?: string; detail?: string }>;
  created_at: string;
}

export interface SplitOut {
  id: string;
  is_start: string;
  is_end: string;
  embargo_days: number;
  holdout_start: string;
  holdout_end: string;
  data_end: string;
  holdout_window_id: string;
  description: string;
}

export interface KillSwitchOut {
  scope: string;
  engaged: boolean;
  reason: string | null;
  engaged_at: string | null;
  engaged_by: string | null;
  release_approval_id: string | null;
  version: number;
}

export interface AlertOut {
  id: number;
  fingerprint: string;
  severity: "P0" | "P1" | "P2" | "P3";
  status: "open" | "acked" | "resolved";
  source: string;
  title: string;
  detail: string;
  evidence: Record<string, unknown>;
  trade_date: string | null;
  first_seen: string;
  last_seen: string;
  count: number;
  acked_by: string | null;
  acked_at: string | null;
}

export interface DailyReportSummary {
  trade_date: string;
  pipeline_run_id: string | null;
  faithfulness_passed: boolean;
  created_at: string;
}

export interface DailyReportOut extends DailyReportSummary {
  thread_id: string;
  markdown: string;
  facts: Record<string, unknown>;
  refs: unknown[];
  faithfulness_issues: unknown[];
  updated_at: string;
}

export interface LLMUsageOut {
  since: string;
  run_id: string | null;
  daily_usd_cap: number;
  totals: {
    calls: number;
    cache_hits: number;
    cost_usd: number;
    input_tokens: number;
    output_tokens: number;
    reasoning_tokens: number;
  };
  by_model: Array<{ provider: string; model: string; calls: number; cost_usd: number }>;
  by_day: Array<{ day: string; provider: string; calls: number; cost_usd: number }>;
}

export interface ApiKeyOut {
  id: number;
  name: string;
  prefix: string;
  role: Role;
  scopes: string[];
  daily_trial_cap: number;
  created_at: string;
  last_used_at: string | null;
  expires_at: string | null;
  revoked_at: string | null;
  secret?: string;
}

export interface AdminUserOut {
  id: string;
  username: string;
  display_name: string;
  role: Role;
  is_active: boolean;
  created_at: string;
  last_login_at: string | null;
}

export interface SettingItemOut {
  key: string;
  value: unknown;
  version: number;
  updated_by: string | null;
  updated_at: string;
}

export type AltDocType = "news" | "announcement" | "report";

export interface AltScorerSummary {
  scorer_id: string;
  uses_llm: boolean;
  model_id: string | null;
  knowledge_cutoff: string | null;
  scored_count: number;
  avg_score: number | null;
}

export interface AltSummaryOut {
  total_documents: number;
  by_type: { news: number; announcement: number; report: number };
  total_chunks: number;
  synthetic_documents: number;
  date_only_documents: number;
  latest_effective_trade_date: string | null;
  latest_published_at: string | null;
  scorers: AltScorerSummary[];
  known_biases: string[];
}

export interface AltDocumentOut {
  doc_id: string;
  doc_type: AltDocType;
  source: string;
  symbol: string | null;
  title: string;
  body_preview: string;
  published_at: string;
  timestamp_precision: "exact" | "date_only" | string;
  effective_trade_date: string | null;
  is_synthetic: boolean;
  score: number | null;
  confidence: number | null;
  event_tags: string[];
  uses_llm: boolean;
  model_id: string | null;
  knowledge_cutoff: string | null;
}

export interface AltDailySentimentPoint {
  trade_date: string;
  n_docs: number;
  n_news: number;
  n_announcements: number;
  news_sent: number | null;
  ann_sent: number | null;
  alt_sent: number | null;
  any_synthetic: boolean;
}

export interface AltRagHitOut {
  chunk_id: string;
  doc_id: string;
  doc_type: AltDocType | string;
  symbol: string | null;
  title: string;
  score: number;
  published_at: string;
  effective_trade_date: string | null;
  is_synthetic: boolean;
  untrusted_source: boolean;
  untrusted_excerpt: string;
}

export interface AltRagSearchOut {
  as_of: string;
  total_visible_chunks: number;
  count: number;
  untrusted_notice: string;
  items: AltRagHitOut[];
}

export interface StrategyVersionOut {
  id: string;
  seq: number;
  name: string;
  parent_id: string | null;
  factor_set: Array<Record<string, unknown>>;
  config_hash: string;
  effective_from: string;
  approval_id: string | null;
  status: string;
  created_by: string;
  created_at: string;
}

export interface PaperAccountOut {
  id: string;
  name: string;
  mode: string;
  strategy_version_id: string;
  strategy_version_seq: number | null;
  strategy_version_name: string | null;
  pin_strategy_version: boolean;
  initial_cash: number;
  cash: number;
  last_trade_date: string | null;
  status: string;
}

export interface PaperAbExperimentOut {
  id: string;
  name: string;
  champion_account_id: string;
  challenger_account_id: string;
  champion_sv_id: string;
  champion_sv_seq: number;
  champion_sv_name: string;
  challenger_sv_id: string;
  challenger_sv_seq: number;
  challenger_sv_name: string;
  mode: "forward" | "replay" | string;
  status: string;
  notes: string;
  created_by: string;
  created_at?: string;
  updated_at?: string;
}

export interface PaperAbLegMetrics {
  n_days: number;
  cum_return: number;
  ann_return: number;
  ann_vol: number;
  sharpe: number | null;
  max_drawdown: number;
  total_fees: number;
  avg_turnover: number | null;
  reconciled_days: number;
  unreconciled_days: number;
}

export interface PaperAbSpreadMetrics {
  cum_excess_return: number;
  ann_excess_return: number;
  tracking_error: number;
  information_ratio: number | null;
  paired_t_stat: number | null;
  p_value: number | null;
  daily_win_rate: number | null;
  max_drawdown_diff: number;
  fee_diff: number;
  n_return_obs: number;
}

export interface PaperAbSeriesPoint {
  trade_date: string;
  champion_nav: number;
  challenger_nav: number;
  spread_nav: number;
  daily_diff: number;
  bench_nav: number | null;
}

export interface PaperAbCompareOut {
  champion: PaperAccountOut;
  challenger: PaperAccountOut;
  n_common_days: number;
  date_start: string | null;
  date_end: string | null;
  champion_metrics: PaperAbLegMetrics | null;
  challenger_metrics: PaperAbLegMetrics | null;
  spread_metrics: PaperAbSpreadMetrics | null;
  warnings: Array<{ code: string; message: string }>;
  series: PaperAbSeriesPoint[];
}
