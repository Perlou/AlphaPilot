-- AlphaPilot 初始数据库架构（完全对齐 docs/design/data-model.md）
-- Postgres 16 · 业务表置于 ap schema，LangGraph checkpoint 置于 lg schema

CREATE SCHEMA IF NOT EXISTS ap;
CREATE SCHEMA IF NOT EXISTS lg;

CREATE EXTENSION IF NOT EXISTS pgcrypto SCHEMA public;
CREATE EXTENSION IF NOT EXISTS citext SCHEMA public;

SET LOCAL search_path = ap, public;

-- ============================================================
-- 1. 公共枚举（data-model.md §2.0）
-- ============================================================
CREATE TYPE ap.user_role        AS ENUM ('researcher', 'approver', 'admin');
CREATE TYPE ap.run_kind         AS ENUM ('research', 'interactive');
CREATE TYPE ap.run_status       AS ENUM ('queued', 'running', 'awaiting_approval', 'completed', 'failed', 'cancelled');
CREATE TYPE ap.run_outcome      AS ENUM ('registered', 'holdout_declined', 'holdout_failed', 'register_declined',
                                         'negative_budget', 'negative_exhausted', 'llm_unavailable');
CREATE TYPE ap.trial_window     AS ENUM ('IS', 'HOLDOUT', 'RESERVED');
CREATE TYPE ap.evidence_level   AS ENUM ('IS', 'PSEUDO_OOS', 'TRUE_OOS');
CREATE TYPE ap.trial_status     AS ENUM ('ok', 'error');
CREATE TYPE ap.trial_pool       AS ENUM ('normal', 'post_gate');
CREATE TYPE ap.factor_kind      AS ENUM ('builtin', 'dsl');
CREATE TYPE ap.factor_status    AS ENUM ('draft', 'candidate', 'approved', 'production', 'retired', 'rejected');
CREATE TYPE ap.approval_kind    AS ENUM ('holdout', 'register', 'promote', 'retire', 'ops_action');
CREATE TYPE ap.approval_status  AS ENUM ('pending', 'approved', 'rejected', 'expired');
CREATE TYPE ap.subject_type     AS ENUM ('run', 'factor', 'strategy_version', 'ops');
CREATE TYPE ap.sv_status        AS ENUM ('active', 'paused', 'superseded');
CREATE TYPE ap.event_type       AS ENUM ('node_start', 'node_end', 'llm', 'tool', 'interrupt', 'guardrail', 'error');
CREATE TYPE ap.job_status       AS ENUM ('queued', 'running', 'succeeded', 'dead', 'cancelled');
CREATE TYPE ap.oms_status       AS ENUM ('SUBMITTING', 'NOT_TRADED', 'PART_TRADED', 'ALL_TRADED', 'CANCELLED', 'REJECTED');
CREATE TYPE ap.direction        AS ENUM ('LONG', 'SHORT');
CREATE TYPE ap.pipeline_status  AS ENUM ('queued', 'running', 'succeeded', 'failed',
                                         'skipped_kill_switch', 'skipped_paused', 'skipped_data');
CREATE TYPE ap.alert_severity   AS ENUM ('P0', 'P1', 'P2', 'P3');
CREATE TYPE ap.alert_status     AS ENUM ('open', 'acked', 'resolved');

-- ============================================================
-- 2. §2.1 用户与认证
-- ============================================================
CREATE TABLE ap.users (
  id            text PRIMARY KEY CHECK (id ~ '^usr_[0-9A-HJKMNP-TV-Z]{26}$'),
  username      public.citext NOT NULL UNIQUE,
  display_name  text NOT NULL,
  password_hash text NOT NULL,
  role          ap.user_role NOT NULL DEFAULT 'researcher',
  is_active     boolean NOT NULL DEFAULT true,
  token_version integer NOT NULL DEFAULT 1,
  created_at    timestamptz NOT NULL DEFAULT now(),
  updated_at    timestamptz NOT NULL DEFAULT now(),
  last_login_at timestamptz
);

CREATE TABLE ap.api_keys (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  user_id         text NOT NULL REFERENCES ap.users(id),
  name            text NOT NULL,
  prefix          char(8) NOT NULL UNIQUE,
  secret_sha256   bytea NOT NULL CHECK (length(secret_sha256) = 32),
  role            ap.user_role NOT NULL,
  scopes          text[] NOT NULL DEFAULT '{}',
  daily_trial_cap integer NOT NULL DEFAULT 60 CHECK (daily_trial_cap >= 0),
  created_at      timestamptz NOT NULL DEFAULT now(),
  last_used_at    timestamptz,
  expires_at      timestamptz,
  revoked_at      timestamptz
);
CREATE INDEX api_keys_user ON ap.api_keys (user_id) WHERE revoked_at IS NULL;

CREATE TABLE ap.revoked_tokens (
  jti        uuid PRIMARY KEY,
  user_id    text NOT NULL REFERENCES ap.users(id),
  expires_at timestamptz NOT NULL,
  revoked_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX revoked_tokens_exp ON ap.revoked_tokens (expires_at);

CREATE TABLE ap.idempotency_keys (
  principal_id    text NOT NULL,
  key             text NOT NULL,
  method          text NOT NULL,
  path            text NOT NULL,
  request_hash    bytea NOT NULL,
  status          text NOT NULL CHECK (status IN ('in_progress', 'done')),
  response_status smallint,
  response_body   jsonb,
  created_at      timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (principal_id, key)
);
CREATE INDEX idempotency_keys_created ON ap.idempotency_keys (created_at);

CREATE TABLE ap.app_settings (
  key        text PRIMARY KEY,
  value      jsonb NOT NULL,
  version    integer NOT NULL DEFAULT 1,
  updated_by text REFERENCES ap.users(id),
  updated_at timestamptz NOT NULL DEFAULT now()
);

-- ============================================================
-- 3. §2.2 数据快照与切分
-- ============================================================
CREATE TABLE ap.data_snapshots (
  id                text PRIMARY KEY CHECK (id LIKE 'snap\_%'),
  content_hash      char(64) NOT NULL UNIQUE,
  schema_version    smallint NOT NULL DEFAULT 1,
  universe_id       text NOT NULL,
  manifest_path     text NOT NULL,
  entries_count     integer NOT NULL,
  n_symbols         integer NOT NULL CHECK (n_symbols > 0),
  date_min          date NOT NULL,
  date_max          date NOT NULL CHECK (date_max >= date_min),
  as_of             date NOT NULL,
  is_synthetic      boolean NOT NULL,
  synthetic_symbols text[] NOT NULL DEFAULT '{}',
  known_biases      jsonb NOT NULL DEFAULT '[]' CHECK (jsonb_typeof(known_biases) = 'array'),
  sources           jsonb NOT NULL DEFAULT '{}',
  quality           jsonb NOT NULL,
  parent_id         text REFERENCES ap.data_snapshots(id),
  created_by        text NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  CHECK (NOT is_synthetic OR known_biases @> '[{"code":"synthetic_data"}]')
);
CREATE INDEX data_snapshots_universe ON ap.data_snapshots (universe_id, as_of DESC);

CREATE TABLE ap.splits (
  id                text PRIMARY KEY CHECK (id ~ '^[a-z][a-z0-9_]{1,31}$'),
  is_start          date NOT NULL,
  is_end            date NOT NULL,
  embargo_days      smallint NOT NULL CHECK (embargo_days >= 0),
  holdout_start     date NOT NULL,
  holdout_end       date NOT NULL,
  data_end          date NOT NULL,
  holdout_window_id text NOT NULL UNIQUE,
  description       text NOT NULL DEFAULT '',
  created_by        text NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  CHECK (is_start < is_end AND is_end < holdout_start AND holdout_start <= holdout_end AND holdout_end <= data_end),
  UNIQUE (id, holdout_window_id),
  EXCLUDE USING gist (daterange(holdout_start, holdout_end, '[]') WITH &&)
);

-- ============================================================
-- 4. §2.3 研究任务
-- ============================================================
CREATE TABLE ap.research_runs (
  id                    text PRIMARY KEY CHECK (id LIKE 'run\_%'),
  kind                  ap.run_kind NOT NULL DEFAULT 'research',
  goal                  text NOT NULL CHECK (length(goal) BETWEEN 4 AND 500),
  status                ap.run_status NOT NULL,
  outcome               ap.run_outcome,
  thread_id             text UNIQUE,
  snapshot_id           text NOT NULL REFERENCES ap.data_snapshots(id),
  cfg                   jsonb NOT NULL,
  split_id              text NOT NULL REFERENCES ap.splits(id),
  max_trials            integer NOT NULL CHECK (max_trials BETWEEN 1 AND 200),
  trials_used           integer NOT NULL DEFAULT 0,
  post_gate_trials_used integer NOT NULL DEFAULT 0,
  post_gate_trials_max  integer NOT NULL DEFAULT 0,
  max_llm_usd           numeric(12,6) NOT NULL CHECK (max_llm_usd > 0),
  llm_cost_usd          numeric(12,6) NOT NULL DEFAULT 0,
  created_by            text NOT NULL REFERENCES ap.users(id),
  actor                 text NOT NULL,
  api_key_id            bigint REFERENCES ap.api_keys(id),
  cancel_requested      boolean NOT NULL DEFAULT false,
  version               integer NOT NULL DEFAULT 1,
  error                 jsonb,
  manifest              jsonb,
  created_at            timestamptz NOT NULL DEFAULT now(),
  started_at            timestamptz,
  finished_at           timestamptz,
  updated_at            timestamptz NOT NULL DEFAULT now(),
  CHECK (trials_used BETWEEN 0 AND max_trials),
  CHECK (post_gate_trials_used <= post_gate_trials_max),
  CHECK ((status IN ('completed', 'failed', 'cancelled')) = (finished_at IS NOT NULL)),
  CHECK (outcome IS NULL OR status = 'completed'),
  CHECK ((kind = 'research' AND thread_id IS NOT DISTINCT FROM id) OR (kind = 'interactive' AND thread_id IS NULL))
);
CREATE INDEX research_runs_status ON ap.research_runs (status, created_at DESC);
CREATE INDEX research_runs_created_by ON ap.research_runs (created_by, created_at DESC);

CREATE TABLE ap.hypotheses (
  id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id        text NOT NULL REFERENCES ap.research_runs(id),
  hid           integer NOT NULL,
  statement     text NOT NULL CHECK (length(statement) <= 200),
  rationale     text NOT NULL CHECK (length(rationale) <= 600),
  family        text NOT NULL,
  expected_sign smallint NOT NULL CHECK (expected_sign IN (1, -1)),
  plan_round    smallint NOT NULL DEFAULT 0,
  status        text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'testing', 'candidate', 'failed')),
  fail_reasons  text[] NOT NULL DEFAULT '{}',
  model         text NOT NULL,
  llm_call_id   bigint,
  created_at    timestamptz NOT NULL DEFAULT now(),
  UNIQUE (run_id, hid)
);

CREATE TABLE ap.research_reports (
  run_id              text PRIMARY KEY REFERENCES ap.research_runs(id),
  markdown_template   text NOT NULL,
  markdown_rendered   text NOT NULL,
  facts               jsonb NOT NULL,
  faithfulness_passed boolean NOT NULL,
  faithfulness_issues jsonb NOT NULL DEFAULT '[]',
  rewrites            smallint NOT NULL DEFAULT 0,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);

-- ============================================================
-- 5. §2.4 trials（只追加）
-- ============================================================
CREATE TABLE ap.trials (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id            text REFERENCES ap.research_runs(id),
  hypothesis_id     bigint REFERENCES ap.hypotheses(id),
  actor             text NOT NULL,
  api_key_id        bigint REFERENCES ap.api_keys(id),
  tool              text NOT NULL CHECK (tool IN ('factor.evaluate', 'backtest.run', 'holdout.evaluate', 'cli_backtest', 'paper_replay')),
  "window"          ap.trial_window NOT NULL,
  range_start       date,
  range_end         date,
  split_id          text NOT NULL REFERENCES ap.splits(id),
  holdout_window_id text,
  approval_id       text,
  parent_trial_id   bigint REFERENCES ap.trials(id),
  expr              text NOT NULL CHECK (length(expr) <= 400),
  canonical_expr    text,
  canonical_hash    char(64),
  canonical_version smallint,
  snapshot_id       text NOT NULL REFERENCES ap.data_snapshots(id),
  horizon           smallint NOT NULL CHECK (horizon BETWEEN 1 AND 60),
  sample_every      smallint NOT NULL CHECK (sample_every BETWEEN 1 AND 60),
  status            ap.trial_status NOT NULL,
  error_code        text,
  error             text,
  ic double precision, icir double precision, t_stat double precision, p_value double precision,
  n_periods integer, ic_h1 double precision, ic_h2 double precision,
  coverage double precision, lookahead_ok boolean, max_corr double precision, max_corr_with text,
  turnover double precision, sr double precision, skew double precision, kurt double precision,
  metrics           jsonb NOT NULL DEFAULT '{}',
  evidence_level    ap.evidence_level NOT NULL,
  contamination     text CHECK (contamination IN ('full', 'partial', 'none', 'unknown')),
  pool              ap.trial_pool NOT NULL DEFAULT 'normal',
  idempotency_key   text NOT NULL UNIQUE,
  duration_ms       integer,
  created_at        timestamptz NOT NULL DEFAULT now(),
  FOREIGN KEY (split_id, holdout_window_id) REFERENCES ap.splits (id, holdout_window_id),
  CHECK (run_id IS NOT NULL OR tool IN ('cli_backtest', 'paper_replay')),
  CHECK (tool NOT IN ('cli_backtest', 'paper_replay') OR (range_start IS NOT NULL AND range_end IS NOT NULL)),
  CHECK ((range_start IS NULL) = (range_end IS NULL) AND (range_start IS NULL OR range_start <= range_end)),
  CHECK (("window" = 'HOLDOUT' AND holdout_window_id IS NOT NULL)
      OR ("window" = 'IS' AND holdout_window_id IS NULL)
      OR "window" = 'RESERVED'),
  CHECK ("window" = 'IS' OR tool IN ('cli_backtest', 'paper_replay') OR approval_id IS NOT NULL),
  CHECK (tool <> 'factor.evaluate' OR "window" = 'IS'),
  CHECK (tool <> 'holdout.evaluate' OR "window" = 'HOLDOUT'),
  CHECK ("window" <> 'RESERVED' OR tool IN ('cli_backtest', 'paper_replay')),
  CHECK (("window" = 'IS') = (evidence_level = 'IS')),
  CHECK ("window" = 'IS' OR evidence_level = 'PSEUDO_OOS'),
  CHECK (("window" = 'IS') = (contamination IS NULL)),
  CHECK (status = 'error' OR canonical_hash IS NOT NULL),
  CHECK (p_value IS NULL OR p_value BETWEEN 0 AND 1)
);
CREATE INDEX trials_run ON ap.trials (run_id, id);
CREATE INDEX trials_dedup ON ap.trials (canonical_hash, snapshot_id, split_id, horizon, sample_every)
  WHERE "window" = 'IS' AND tool = 'factor.evaluate';
CREATE INDEX trials_is_window ON ap.trials (id) WHERE "window" = 'IS';
CREATE INDEX trials_created_at ON ap.trials (created_at);
CREATE INDEX trials_actor_day ON ap.trials (api_key_id, created_at) WHERE api_key_id IS NOT NULL;
CREATE UNIQUE INDEX trials_holdout_once
  ON ap.trials (holdout_window_id, canonical_hash) WHERE "window" = 'HOLDOUT' AND tool = 'holdout.evaluate';

CREATE TABLE ap.hypothesis_trials (
  hypothesis_id bigint NOT NULL REFERENCES ap.hypotheses(id),
  trial_id      bigint NOT NULL REFERENCES ap.trials(id),
  reused        boolean NOT NULL,
  created_at    timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (hypothesis_id, trial_id)
);

-- ============================================================
-- 6. §2.5 因子与生命周期
-- ============================================================
CREATE TABLE ap.factors (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  name              text NOT NULL UNIQUE,
  kind              ap.factor_kind NOT NULL,
  expr              text,
  canonical_hash    char(64),
  canonical_version smallint,
  family            text,
  description       text NOT NULL DEFAULT '',
  status            ap.factor_status NOT NULL DEFAULT 'draft',
  origin_run_id     text REFERENCES ap.research_runs(id),
  origin_trial_id   bigint REFERENCES ap.trials(id),
  holdout_trial_id  bigint REFERENCES ap.trials(id),
  snapshot_id       text REFERENCES ap.data_snapshots(id),
  is_synthetic      boolean NOT NULL DEFAULT false,
  approved_at       timestamptz,
  production_at     timestamptz,
  retired_at        timestamptz,
  version           integer NOT NULL DEFAULT 1,
  created_by        text NOT NULL,
  created_at        timestamptz NOT NULL DEFAULT now(),
  updated_at        timestamptz NOT NULL DEFAULT now(),
  CHECK (kind = 'builtin' OR name ~ '^[a-z][a-z0-9_]{2,40}$'),
  CHECK (kind = 'builtin' OR (expr IS NOT NULL AND canonical_hash IS NOT NULL)),
  CHECK (kind = 'builtin' OR status IN ('draft', 'candidate', 'retired', 'rejected') OR origin_trial_id IS NOT NULL),
  CHECK (status NOT IN ('approved', 'production') OR kind = 'builtin' OR approved_at IS NOT NULL),
  CHECK (status <> 'production' OR NOT is_synthetic)
);
CREATE UNIQUE INDEX factors_live_hash ON ap.factors (canonical_hash)
  WHERE status IN ('candidate', 'approved', 'production');
CREATE INDEX factors_status ON ap.factors (status);

CREATE TABLE ap.factor_events (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  factor_id   bigint NOT NULL REFERENCES ap.factors(id),
  event       text NOT NULL CHECK (event IN ('created', 'proposed', 'register_rejected', 'register_expired', 'approved',
                                             'promoted', 'retired', 'health_warning')),
  from_status ap.factor_status,
  to_status   ap.factor_status NOT NULL,
  approval_id text,
  actor       text NOT NULL,
  reason      text,
  payload     jsonb NOT NULL DEFAULT '{}',
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX factor_events_factor ON ap.factor_events (factor_id, id);

-- ============================================================
-- 7. §2.6 审批与审批明细
-- ============================================================
CREATE TABLE ap.approvals (
  id                          text PRIMARY KEY CHECK (id LIKE 'apv\_%'),
  kind                        ap.approval_kind NOT NULL,
  status                      ap.approval_status NOT NULL DEFAULT 'pending',
  subject_type                ap.subject_type NOT NULL,
  subject_id                  text NOT NULL,
  subject_run_id              text REFERENCES ap.research_runs(id),
  subject_factor_id           bigint REFERENCES ap.factors(id),
  subject_strategy_version_id text,
  gate                        text CHECK (gate IN ('holdout', 'register')),
  round                       smallint NOT NULL DEFAULT 0,
  interrupt_id                text,
  action                      text CHECK (action IN ('pause_strategy', 'retire_factor', 'rerun_data_update', 'rerun_pipeline',
                                                     'reduce_gross', 'no_action', 'release_kill_switch')),
  fingerprint                 text,
  payload                     jsonb NOT NULL,
  decision                    jsonb,
  reason                      text,
  requested_by                text NOT NULL,
  requested_at                timestamptz NOT NULL DEFAULT now(),
  decided_by                  text,
  decided_at                  timestamptz,
  self_approved               boolean,
  expires_at                  timestamptz NOT NULL,
  version                     integer NOT NULL DEFAULT 1,
  CHECK (CASE kind
           WHEN 'holdout'    THEN subject_type = 'run' AND subject_run_id IS NOT NULL AND gate = 'holdout'
           WHEN 'register'   THEN subject_type = 'run' AND subject_run_id IS NOT NULL AND gate = 'register'
           WHEN 'promote'    THEN subject_type = 'factor' AND subject_factor_id IS NOT NULL
           WHEN 'retire'     THEN subject_type = 'factor' AND subject_factor_id IS NOT NULL
           WHEN 'ops_action' THEN subject_type = 'ops' AND action IS NOT NULL AND fingerprint IS NOT NULL
         END),
  CHECK (num_nonnulls(subject_run_id, subject_factor_id, subject_strategy_version_id) <= 1),
  CHECK ((status = 'pending') = (decided_at IS NULL)),
  CHECK (status NOT IN ('approved', 'rejected')
         OR (decided_by IS NOT NULL AND decided_by LIKE 'usr\_%' AND reason IS NOT NULL AND length(btrim(reason)) >= 10)),
  CHECK (status <> 'expired' OR (decided_by IS NOT NULL AND decided_by IN ('system:expiry', 'system:cancel') AND reason IS NOT NULL))
);
CREATE UNIQUE INDEX approvals_gate_once ON ap.approvals (subject_run_id, gate, round)
  WHERE kind IN ('holdout', 'register');
CREATE UNIQUE INDEX approvals_factor_pending ON ap.approvals (subject_factor_id, kind)
  WHERE kind IN ('promote', 'retire') AND status = 'pending';
CREATE UNIQUE INDEX approvals_ops_once ON ap.approvals (fingerprint)
  WHERE kind = 'ops_action' AND status = 'pending';
CREATE INDEX approvals_pending ON ap.approvals (kind, requested_at) WHERE status = 'pending';
CREATE INDEX approvals_expiry ON ap.approvals (expires_at) WHERE status = 'pending';

CREATE TABLE ap.approval_items (
  approval_id       text NOT NULL REFERENCES ap.approvals(id),
  item_no           smallint NOT NULL,
  trial_id          bigint REFERENCES ap.trials(id),
  factor_id         bigint REFERENCES ap.factors(id),
  canonical_hash    char(64) NOT NULL,
  hard_fail         boolean NOT NULL DEFAULT false,
  hard_fail_reasons text[] NOT NULL DEFAULT '{}',
  selected          boolean,
  PRIMARY KEY (approval_id, item_no),
  CHECK (num_nonnulls(trial_id, factor_id) >= 1),
  CHECK (NOT (hard_fail AND selected IS TRUE))
);
CREATE INDEX approval_items_hash ON ap.approval_items (canonical_hash);

-- ============================================================
-- 8. §2.7 策略版本与回测
-- ============================================================
CREATE TABLE ap.strategy_versions (
  id             text PRIMARY KEY CHECK (id LIKE 'sv\_%'),
  seq            integer NOT NULL UNIQUE,
  name           text NOT NULL,
  parent_id      text REFERENCES ap.strategy_versions(id),
  factor_set     jsonb NOT NULL,
  config_yaml    text NOT NULL,
  config_hash    char(64) NOT NULL,
  effective_from date NOT NULL,
  approval_id    text REFERENCES ap.approvals(id),
  status         ap.sv_status NOT NULL DEFAULT 'active',
  created_by     text NOT NULL,
  created_at     timestamptz NOT NULL DEFAULT now(),
  CHECK (approval_id IS NOT NULL OR seq = 1)
);
CREATE UNIQUE INDEX strategy_versions_one_active ON ap.strategy_versions ((true)) WHERE status = 'active';

CREATE TABLE ap.strategy_version_factors (
  strategy_version_id text NOT NULL REFERENCES ap.strategy_versions(id),
  factor_id           bigint NOT NULL REFERENCES ap.factors(id),
  position            smallint NOT NULL,
  PRIMARY KEY (strategy_version_id, factor_id)
);

CREATE TABLE ap.backtests (
  id                  text PRIMARY KEY CHECK (id LIKE 'bt\_%'),
  kind                text NOT NULL CHECK (kind IN ('factor_topn', 'factor_quantile', 'strategy', 'grid')),
  run_id              text REFERENCES ap.research_runs(id),
  trial_id            bigint REFERENCES ap.trials(id),
  strategy_version_id text REFERENCES ap.strategy_versions(id),
  "window"            text NOT NULL CHECK ("window" IN ('IS', 'HOLDOUT', 'RESERVED', 'FORWARD')),
  snapshot_id         text NOT NULL REFERENCES ap.data_snapshots(id),
  config              jsonb NOT NULL,
  config_hash         char(64) NOT NULL,
  metrics             jsonb NOT NULL,
  nav_path            text NOT NULL,
  nav_sha256          char(64) NOT NULL,
  manifest            jsonb NOT NULL,
  evidence_level      ap.evidence_level NOT NULL,
  is_synthetic        boolean NOT NULL,
  created_by          text NOT NULL,
  created_at          timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX backtests_run ON ap.backtests (run_id);
CREATE INDEX backtests_trial ON ap.backtests (trial_id);

-- 补齐循环外键
ALTER TABLE ap.trials ADD CONSTRAINT fk_trials_approval_id FOREIGN KEY (approval_id) REFERENCES ap.approvals(id);
ALTER TABLE ap.factor_events ADD CONSTRAINT fk_factor_events_approval_id FOREIGN KEY (approval_id) REFERENCES ap.approvals(id);
ALTER TABLE ap.approvals ADD CONSTRAINT fk_approvals_subject_sv FOREIGN KEY (subject_strategy_version_id) REFERENCES ap.strategy_versions(id);

-- ============================================================
-- 9. §2.8 事件、LLM、队列
-- ============================================================
CREATE TABLE ap.agent_events (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  run_id     text REFERENCES ap.research_runs(id),
  thread_id  text,
  node       text,
  step       integer,
  type       ap.event_type NOT NULL,
  payload    jsonb NOT NULL,
  trace_id   text,
  ts         timestamptz NOT NULL DEFAULT now(),
  CHECK (run_id IS NOT NULL OR coalesce(thread_id, '') LIKE 'monitor:%'),
  CHECK (pg_column_size(payload) <= 65536)
);
CREATE INDEX agent_events_run ON ap.agent_events (run_id, id) WHERE run_id IS NOT NULL;
CREATE INDEX agent_events_thread ON ap.agent_events (thread_id, id);
CREATE INDEX agent_events_guardrail ON ap.agent_events (ts) WHERE type = 'guardrail';

CREATE TABLE ap.llm_calls (
  id                      bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  logical_call_id         uuid NOT NULL,
  attempt                 smallint NOT NULL,
  run_id                  text REFERENCES ap.research_runs(id),
  thread_id               text,
  node                    text,
  role                    text NOT NULL,
  step                    integer,
  provider                text NOT NULL,
  model                   text NOT NULL,
  model_version           text,
  mode                    text,
  thinking                boolean,
  effort                  text,
  endpoint                text,
  input_tokens_cache_hit  integer NOT NULL DEFAULT 0,
  input_tokens_cache_miss integer NOT NULL DEFAULT 0,
  output_tokens           integer NOT NULL DEFAULT 0,
  reasoning_tokens        integer NOT NULL DEFAULT 0,
  cache_write_tokens      integer NOT NULL DEFAULT 0,
  cost_usd                numeric(12,6) NOT NULL DEFAULT 0,
  price_version           text NOT NULL,
  peak                    boolean,
  latency_ms              integer,
  ts_start                timestamptz NOT NULL,
  ts_end                  timestamptz,
  cache_hit               boolean NOT NULL DEFAULT false,
  cache_key               char(64),
  fallback_from           text[] NOT NULL DEFAULT '{}',
  outcome                 text NOT NULL CHECK (outcome IN ('ok', 'empty', 'invalid', 'repaired', 'refusal', 'length',
                                                           'timeout', 'rate_limited', 'server_error', 'bad_request')),
  finish_reason           text,
  error_code              text,
  request_id              text,
  CHECK (NOT cache_hit OR cost_usd = 0)
);
CREATE INDEX llm_calls_run ON ap.llm_calls (run_id, id);
CREATE INDEX llm_calls_ts ON ap.llm_calls (ts_start, provider);

CREATE TABLE ap.llm_cache (
  key            char(64) PRIMARY KEY,
  provider       text NOT NULL,
  model          text NOT NULL,
  role           text NOT NULL,
  prompt_version text NOT NULL,
  request_json   bytea NOT NULL,
  response_json  bytea NOT NULL,
  parsed_json    jsonb,
  usage          jsonb NOT NULL,
  orig_cost_usd  numeric(12,6) NOT NULL,
  pinned         boolean NOT NULL DEFAULT false,
  created_at     timestamptz NOT NULL DEFAULT now(),
  hit_count      integer NOT NULL DEFAULT 0,
  last_hit_at    timestamptz
);

CREATE TABLE ap.llm_reservations (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id     text REFERENCES ap.research_runs(id),
  day        date NOT NULL,
  est_usd    numeric(12,6) NOT NULL,
  pool       text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);
CREATE INDEX llm_reservations_day ON ap.llm_reservations (day, expires_at);

CREATE TABLE ap.trial_reservations (
  id         uuid PRIMARY KEY DEFAULT gen_random_uuid(),
  run_id     text NOT NULL REFERENCES ap.research_runs(id),
  api_key_id bigint REFERENCES ap.api_keys(id),
  day        date NOT NULL,
  n          integer NOT NULL CHECK (n > 0),
  pool       text NOT NULL DEFAULT 'explore' CHECK (pool IN ('explore', 'post_gate')),
  created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL
);
CREATE INDEX trial_reservations_day ON ap.trial_reservations (day, expires_at);

CREATE TABLE ap.jobs (
  id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  kind         text NOT NULL CHECK (kind IN ('research.start', 'research.resume', 'data.update',
                                             'pipeline.daily', 'monitor.daily', 'eval.run')),
  payload      jsonb NOT NULL,
  status       ap.job_status NOT NULL DEFAULT 'queued',
  priority     smallint NOT NULL DEFAULT 0,
  run_after    timestamptz NOT NULL DEFAULT now(),
  attempts     smallint NOT NULL DEFAULT 0,
  max_attempts smallint NOT NULL DEFAULT 4,
  unique_key   text NOT NULL UNIQUE,
  locked_by    text,
  locked_at    timestamptz,
  heartbeat_at timestamptz,
  last_error   jsonb,
  result       jsonb,
  created_at   timestamptz NOT NULL DEFAULT now(),
  finished_at  timestamptz,
  CHECK (attempts BETWEEN 0 AND max_attempts),
  CHECK ((status = 'running') = (locked_by IS NOT NULL)),
  CHECK ((status IN ('succeeded', 'dead', 'cancelled')) = (finished_at IS NOT NULL))
);
CREATE INDEX jobs_ready ON ap.jobs (priority DESC, run_after, id) WHERE status = 'queued';
CREATE INDEX jobs_running ON ap.jobs (heartbeat_at) WHERE status = 'running';

-- ============================================================
-- 10. §2.9 模拟盘
-- ============================================================
CREATE TABLE ap.paper_accounts (
  id                  text PRIMARY KEY CHECK (id ~ '^[a-z][a-z0-9-]{2,31}$'),
  name                text NOT NULL,
  mode                text NOT NULL CHECK (mode IN ('forward', 'replay')),
  strategy_version_id text NOT NULL REFERENCES ap.strategy_versions(id),
  initial_cash        numeric(18,2) NOT NULL CHECK (initial_cash > 0),
  cash                numeric(18,2) NOT NULL,
  last_trade_date     date,
  cost_model          jsonb NOT NULL,
  status              text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'closed')),
  version             integer NOT NULL DEFAULT 1,
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ap.pipeline_runs (
  id                  text PRIMARY KEY CHECK (id LIKE 'pl\_%'),
  account_id          text NOT NULL REFERENCES ap.paper_accounts(id),
  trade_date          date NOT NULL,
  mode                text NOT NULL CHECK (mode IN ('forward', 'replay')),
  strategy_version_id text NOT NULL REFERENCES ap.strategy_versions(id),
  snapshot_id         text REFERENCES ap.data_snapshots(id),
  status              ap.pipeline_status NOT NULL DEFAULT 'queued',
  steps               jsonb NOT NULL DEFAULT '[]',
  manifest            jsonb,
  error               jsonb,
  job_id              bigint REFERENCES ap.jobs(id),
  started_at          timestamptz,
  finished_at         timestamptz,
  created_at          timestamptz NOT NULL DEFAULT now(),
  UNIQUE (account_id, trade_date)
);

CREATE TABLE ap.orders (
  id                bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  client_order_id   text NOT NULL UNIQUE,
  account_id        text NOT NULL REFERENCES ap.paper_accounts(id),
  pipeline_run_id   text REFERENCES ap.pipeline_runs(id),
  trade_date        date NOT NULL,
  symbol            text NOT NULL CHECK (symbol ~ '^\d{6}\.(SSE|SZSE|BSE)$'),
  direction         ap.direction NOT NULL,
  "offset"          text NOT NULL DEFAULT '',
  price             numeric(12,4) NOT NULL CHECK (price > 0),
  volume            numeric(18,4) NOT NULL CHECK (volume > 0),
  traded            numeric(18,4) NOT NULL DEFAULT 0,
  status            ap.oms_status NOT NULL DEFAULT 'SUBMITTING',
  exchange_order_id text,
  reason            text NOT NULL DEFAULT '',
  outcome           text,
  rebalance         jsonb,
  created_at        timestamptz NOT NULL,
  updated_at        timestamptz NOT NULL,
  CHECK (traded >= 0 AND traded <= volume),
  CHECK (status <> 'ALL_TRADED' OR traded = volume)
);
CREATE INDEX orders_account_day ON ap.orders (account_id, trade_date);
CREATE INDEX orders_active ON ap.orders (account_id) WHERE status IN ('SUBMITTING', 'NOT_TRADED', 'PART_TRADED');

CREATE TABLE ap.trades (
  id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  account_id      text NOT NULL REFERENCES ap.paper_accounts(id),
  trade_id        text NOT NULL,
  client_order_id text NOT NULL REFERENCES ap.orders(client_order_id),
  trade_date      date NOT NULL,
  symbol          text NOT NULL,
  direction       ap.direction NOT NULL,
  price           numeric(12,4) NOT NULL,
  volume          numeric(18,4) NOT NULL CHECK (volume > 0),
  fee             numeric(18,2) NOT NULL,
  fee_breakdown   jsonb NOT NULL,
  ts              timestamptz NOT NULL,
  UNIQUE (account_id, trade_id)
);

CREATE TABLE ap.oms_events (
  seq             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  account_id      text NOT NULL REFERENCES ap.paper_accounts(id),
  pipeline_run_id text REFERENCES ap.pipeline_runs(id),
  type            text NOT NULL CHECK (type IN ('order_request', 'order', 'trade', 'positions_snapshot',
                                                'cancel_request', 'halt', 'resume', 'settle')),
  payload         jsonb NOT NULL,
  ts              timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX oms_events_account ON ap.oms_events (account_id, seq);

CREATE TABLE ap.positions_daily (
  account_id   text NOT NULL REFERENCES ap.paper_accounts(id),
  trade_date   date NOT NULL,
  symbol       text NOT NULL,
  volume       numeric(18,4) NOT NULL,
  yd_volume    numeric(18,4) NOT NULL,
  avg_price    numeric(12,4) NOT NULL,
  close_price  numeric(12,4),
  market_value numeric(18,2),
  realized_pnl numeric(18,2) NOT NULL DEFAULT 0,
  PRIMARY KEY (account_id, trade_date, symbol),
  CHECK (volume >= 0 AND yd_volume >= 0 AND yd_volume <= volume)
);

CREATE TABLE ap.nav_daily (
  account_id    text NOT NULL REFERENCES ap.paper_accounts(id),
  trade_date    date NOT NULL,
  cash          numeric(18,2) NOT NULL,
  market_value  numeric(18,2) NOT NULL,
  equity        numeric(18,2) NOT NULL,
  nav           double precision NOT NULL,
  bench_close   double precision,
  bench_nav     double precision,
  daily_ret     double precision,
  fees          numeric(18,2) NOT NULL DEFAULT 0,
  turnover      double precision,
  n_positions   integer NOT NULL,
  reconciled    boolean NOT NULL,
  recon_diffs   jsonb NOT NULL DEFAULT '[]',
  PRIMARY KEY (account_id, trade_date)
);

CREATE TABLE ap.kill_switch_state (
  scope               text PRIMARY KEY,
  engaged             boolean NOT NULL DEFAULT false,
  reason              text,
  engaged_at          timestamptz,
  engaged_by          text,
  release_approval_id text REFERENCES ap.approvals(id),
  released_at         timestamptz,
  released_by         text,
  version             integer NOT NULL DEFAULT 1,
  CHECK (NOT engaged OR (reason IS NOT NULL AND engaged_at IS NOT NULL)),
  CHECK (engaged OR released_at IS NOT NULL OR engaged_at IS NULL)
);

-- ============================================================
-- 11. §2.10 告警、日报、审计
-- ============================================================
CREATE TABLE ap.alerts (
  id          bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  fingerprint text NOT NULL,
  severity    ap.alert_severity NOT NULL,
  status      ap.alert_status NOT NULL DEFAULT 'open',
  source      text NOT NULL CHECK (source IN ('risk', 'pipeline', 'monitor', 'job', 'data', 'audit')),
  title       text NOT NULL,
  detail      text NOT NULL DEFAULT '',
  evidence    jsonb NOT NULL DEFAULT '{}',
  trade_date  date,
  first_seen  timestamptz NOT NULL DEFAULT now(),
  last_seen   timestamptz NOT NULL DEFAULT now(),
  count       integer NOT NULL DEFAULT 1,
  acked_by    text,
  acked_at    timestamptz,
  resolved_at timestamptz
);
CREATE UNIQUE INDEX alerts_open_fingerprint ON ap.alerts (fingerprint) WHERE status <> 'resolved';

CREATE TABLE ap.daily_reports (
  trade_date          date PRIMARY KEY,
  pipeline_run_id     text REFERENCES ap.pipeline_runs(id),
  thread_id           text NOT NULL,
  markdown            text NOT NULL,
  facts               jsonb NOT NULL,
  refs                jsonb NOT NULL DEFAULT '[]',
  faithfulness_passed boolean NOT NULL,
  faithfulness_issues jsonb NOT NULL DEFAULT '[]',
  created_at          timestamptz NOT NULL DEFAULT now(),
  updated_at          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE ap.audit_log (
  id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
  chain_seq  bigint NOT NULL UNIQUE,
  ts         timestamptz NOT NULL DEFAULT clock_timestamp(),
  actor      text NOT NULL,
  action     text NOT NULL,
  subject    text NOT NULL,
  before     jsonb,
  after      jsonb,
  request_id text,
  trace_id   text,
  prev_hash  bytea NOT NULL CHECK (length(prev_hash) = 32),
  hash       bytea NOT NULL UNIQUE CHECK (length(hash) = 32)
);
CREATE INDEX audit_log_subject ON ap.audit_log (subject, chain_seq);

CREATE TABLE ap.audit_anchors (
  anchored_at timestamptz PRIMARY KEY DEFAULT now(),
  chain_seq   bigint NOT NULL,
  hash        bytea NOT NULL,
  exported_to text NOT NULL
);

-- ============================================================
-- 12. 视图（§4.2）
-- ============================================================
CREATE VIEW ap.ledger_is AS
  SELECT id, run_id, tool, status, coalesce(p_value, 1.0) AS p, sr, n_periods, skew, kurt
  FROM ap.trials
  WHERE "window" = 'IS' AND tool IN ('factor.evaluate', 'backtest.run');

-- ============================================================
-- 13. 只追加触发器（§4.1）
-- ============================================================
CREATE FUNCTION ap.forbid_mutation() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  RAISE EXCEPTION '% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP
    USING ERRCODE = 'insufficient_privilege';
END $$;

CREATE TRIGGER trials_no_update   BEFORE UPDATE ON ap.trials FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER trials_no_delete   BEFORE DELETE ON ap.trials FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER trials_no_truncate BEFORE TRUNCATE ON ap.trials FOR EACH STATEMENT EXECUTE FUNCTION ap.forbid_mutation();

CREATE TRIGGER hypothesis_trials_no_update   BEFORE UPDATE ON ap.hypothesis_trials FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER hypothesis_trials_no_delete   BEFORE DELETE ON ap.hypothesis_trials FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER hypothesis_trials_no_truncate BEFORE TRUNCATE ON ap.hypothesis_trials FOR EACH STATEMENT EXECUTE FUNCTION ap.forbid_mutation();

CREATE TRIGGER factor_events_no_update   BEFORE UPDATE ON ap.factor_events FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER factor_events_no_delete   BEFORE DELETE ON ap.factor_events FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER factor_events_no_truncate BEFORE TRUNCATE ON ap.factor_events FOR EACH STATEMENT EXECUTE FUNCTION ap.forbid_mutation();

CREATE TRIGGER audit_log_no_update   BEFORE UPDATE ON ap.audit_log FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER audit_log_no_delete   BEFORE DELETE ON ap.audit_log FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER audit_log_no_truncate BEFORE TRUNCATE ON ap.audit_log FOR EACH STATEMENT EXECUTE FUNCTION ap.forbid_mutation();

CREATE TRIGGER trades_no_update   BEFORE UPDATE ON ap.trades FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER trades_no_delete   BEFORE DELETE ON ap.trades FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER trades_no_truncate BEFORE TRUNCATE ON ap.trades FOR EACH STATEMENT EXECUTE FUNCTION ap.forbid_mutation();

CREATE TRIGGER oms_events_no_update   BEFORE UPDATE ON ap.oms_events FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER oms_events_no_delete   BEFORE DELETE ON ap.oms_events FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER oms_events_no_truncate BEFORE TRUNCATE ON ap.oms_events FOR EACH STATEMENT EXECUTE FUNCTION ap.forbid_mutation();

CREATE TRIGGER data_snapshots_no_update   BEFORE UPDATE ON ap.data_snapshots FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER data_snapshots_no_delete   BEFORE DELETE ON ap.data_snapshots FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER data_snapshots_no_truncate BEFORE TRUNCATE ON ap.data_snapshots FOR EACH STATEMENT EXECUTE FUNCTION ap.forbid_mutation();

CREATE TRIGGER splits_no_update   BEFORE UPDATE ON ap.splits FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER splits_no_delete   BEFORE DELETE ON ap.splits FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();
CREATE TRIGGER splits_no_truncate BEFORE TRUNCATE ON ap.splits FOR EACH STATEMENT EXECUTE FUNCTION ap.forbid_mutation();

-- ============================================================
-- 14. 状态机与保护触发器（§2.6、§3.2）
-- ============================================================
CREATE FUNCTION ap.factors_transition() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE ok boolean;
BEGIN
  IF NEW.status = OLD.status THEN RETURN NEW; END IF;
  ok := (OLD.status, NEW.status) IN (('draft','candidate'), ('candidate','approved'), ('candidate','retired'),
                                     ('candidate','rejected'),
                                     ('approved','production'), ('approved','retired'), ('production','retired'));
  IF NOT ok THEN RAISE EXCEPTION 'factors: illegal transition % -> %', OLD.status, NEW.status; END IF;
  IF (NEW.status IN ('approved','production','rejected')
      OR (NEW.status = 'retired' AND OLD.status IN ('approved','production')))
     AND nullif(current_setting('ap.approval_id', true), '') IS NULL THEN
    RAISE EXCEPTION 'factors: % -> % requires ap.approval_id', OLD.status, NEW.status;
  END IF;
  NEW.version := OLD.version + 1;
  NEW.updated_at := now();
  INSERT INTO ap.factor_events (factor_id, event, from_status, to_status, approval_id, actor, reason)
  VALUES (OLD.id,
          CASE NEW.status
            WHEN 'candidate'  THEN 'proposed'
            WHEN 'approved'   THEN 'approved'
            WHEN 'production' THEN 'promoted'
            WHEN 'rejected'   THEN CASE WHEN coalesce(current_setting('ap.actor', true), '') LIKE 'system:%'
                                        THEN 'register_expired' ELSE 'register_rejected' END
            ELSE 'retired'
          END,
          OLD.status, NEW.status,
          nullif(current_setting('ap.approval_id', true), ''),
          coalesce(nullif(current_setting('ap.actor', true), ''), 'unknown'),
          nullif(current_setting('ap.reason', true), ''));
  RETURN NEW;
END $$;
CREATE TRIGGER factors_transition BEFORE UPDATE OF status ON ap.factors FOR EACH ROW EXECUTE FUNCTION ap.factors_transition();

CREATE FUNCTION ap.approvals_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF NEW.payload IS DISTINCT FROM OLD.payload OR NEW.kind <> OLD.kind
     OR NEW.subject_id <> OLD.subject_id OR NEW.requested_by <> OLD.requested_by THEN
    RAISE EXCEPTION 'approvals: payload/subject are immutable' USING ERRCODE = 'check_violation';
  END IF;
  IF OLD.status <> 'pending' THEN
    RAISE EXCEPTION 'approvals: % is terminal and immutable', OLD.status USING ERRCODE = 'check_violation';
  END IF;
  IF NEW.status <> OLD.status THEN NEW.version := OLD.version + 1; END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER approvals_guard BEFORE UPDATE ON ap.approvals FOR EACH ROW EXECUTE FUNCTION ap.approvals_guard();

CREATE FUNCTION ap.approval_items_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  IF (SELECT status FROM ap.approvals WHERE id = NEW.approval_id) <> 'pending' THEN
    RAISE EXCEPTION 'approval_items: parent approval already decided';
  END IF;
  IF NEW.canonical_hash <> OLD.canonical_hash OR NEW.hard_fail <> OLD.hard_fail THEN
    RAISE EXCEPTION 'approval_items: only "selected" is mutable';
  END IF;
  RETURN NEW;
END $$;
CREATE TRIGGER approval_items_guard BEFORE UPDATE ON ap.approval_items FOR EACH ROW EXECUTE FUNCTION ap.approval_items_guard();

-- ============================================================
-- 15. 审计哈希链触发器（§5）
-- ============================================================
CREATE FUNCTION ap.audit_payload(a ap.audit_log) RETURNS bytea LANGUAGE sql IMMUTABLE AS $$
  SELECT convert_to(concat_ws(E'\x1f', a.chain_seq::text,
           to_char(a.ts AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS.US"Z"'),
           a.actor, a.action, a.subject,
           coalesce(a.before::text, 'null'), coalesce(a.after::text, 'null')), 'UTF8') $$;

CREATE FUNCTION ap.audit_chain() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE last ap.audit_log%ROWTYPE;
BEGIN
  PERFORM pg_advisory_xact_lock(hashtext('audit_log'));
  SELECT * INTO last FROM ap.audit_log ORDER BY chain_seq DESC LIMIT 1;
  NEW.chain_seq := coalesce(last.chain_seq, 0) + 1;
  NEW.prev_hash := coalesce(last.hash, '\x0000000000000000000000000000000000000000000000000000000000000000'::bytea);
  NEW.ts        := clock_timestamp();
  NEW.hash      := public.digest(NEW.prev_hash || ap.audit_payload(NEW), 'sha256');
  RETURN NEW;
END $$;
CREATE TRIGGER audit_chain BEFORE INSERT ON ap.audit_log FOR EACH ROW EXECUTE FUNCTION ap.audit_chain();

-- ============================================================
-- 16. 受控函数：expire_approval & engage_kill_switch（§2.6、§2.9）
-- ============================================================
CREATE FUNCTION ap.expire_approval(p_id text, p_now timestamptz DEFAULT now()) RETURNS boolean
  LANGUAGE plpgsql SECURITY DEFINER SET search_path = ap AS $$
DECLARE a ap.approvals%ROWTYPE; rk ap.run_kind; ttl integer; msg text;
BEGIN
  SELECT * INTO a FROM ap.approvals WHERE id = p_id AND status = 'pending' AND expires_at < p_now FOR UPDATE;
  IF NOT FOUND THEN RETURN false; END IF;
  ttl := greatest(1, round(extract(epoch FROM a.expires_at - a.requested_at) / 3600)::integer);
  msg := format('审批超过 %s 小时未处理，系统自动过期', ttl);
  PERFORM set_config('ap.approval_id', p_id, true);
  PERFORM set_config('ap.actor', 'system:expiry', true);
  PERFORM set_config('ap.reason', msg, true);
  UPDATE ap.approvals
     SET status = 'expired',
         decision = '{"decision":"expire"}'::jsonb,
         reason = msg,
         decided_by = 'system:expiry',
         decided_at = p_now
   WHERE id = p_id;
  IF a.kind = 'register' THEN
    UPDATE ap.factors SET status = 'rejected'
     WHERE status = 'candidate' AND id IN (SELECT factor_id FROM ap.approval_items WHERE approval_id = p_id);
  END IF;
  INSERT INTO ap.audit_log (actor, action, subject, before, after)
  VALUES ('system:expiry', 'approval.expire', 'approval:' || p_id,
          jsonb_build_object('status', 'pending'), jsonb_build_object('status', 'expired', 'reason', msg));
  SELECT kind INTO rk FROM ap.research_runs WHERE id = a.subject_run_id;
  IF a.kind IN ('holdout', 'register') AND rk = 'research' THEN
    INSERT INTO ap.jobs (kind, payload, unique_key)
    VALUES ('research.resume',
            jsonb_build_object('run_id', a.subject_run_id, 'approval_id', p_id, 'gate', a.gate,
                               'decision', 'expire', 'reason', msg, 'decided_by', 'system:expiry'),
            'research.resume:' || p_id)
    ON CONFLICT (unique_key) DO NOTHING;
    PERFORM pg_notify('jobs_new', '');
  END IF;
  RETURN true;
END $$;

CREATE FUNCTION ap.engage_kill_switch(p_scope text, p_reason text, p_actor text) RETURNS void
  LANGUAGE plpgsql SECURITY DEFINER SET search_path = ap AS $$
BEGIN
  INSERT INTO ap.kill_switch_state (scope, engaged, reason, engaged_at, engaged_by, version)
  VALUES (p_scope, true, p_reason, now(), p_actor, 1)
  ON CONFLICT (scope) DO UPDATE
    SET engaged = true,
        reason = EXCLUDED.reason,
        engaged_at = now(),
        engaged_by = EXCLUDED.engaged_by,
        version = ap.kill_switch_state.version + 1;
  PERFORM pg_notify('notifications', json_build_object('t', 'kill_switch.engaged', 'scope', p_scope)::text);
END $$;

-- ============================================================
-- 17. NOTIFY 触发器（§7）
-- ============================================================
CREATE FUNCTION ap.notify_run_events() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE r record;
BEGIN
  FOR r IN SELECT run_id, max(id) AS max_id FROM new_rows WHERE run_id IS NOT NULL GROUP BY run_id LOOP
    PERFORM pg_notify('run_events', json_build_object('r', r.run_id, 'i', r.max_id)::text);
  END LOOP;
  RETURN NULL;
END $$;
CREATE TRIGGER agent_events_notify AFTER INSERT ON ap.agent_events
  REFERENCING NEW TABLE AS new_rows FOR EACH STATEMENT EXECUTE FUNCTION ap.notify_run_events();

CREATE FUNCTION ap.notify_run_status() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM pg_notify('run_status', json_build_object('r', NEW.id, 's', NEW.status, 'p', OLD.status)::text);
  PERFORM pg_notify('notifications', json_build_object('t', 'run.status', 'r', NEW.id, 's', NEW.status)::text);
  RETURN NULL;
END $$;
CREATE TRIGGER research_runs_status_notify AFTER UPDATE OF status ON ap.research_runs
  FOR EACH ROW WHEN (OLD.status IS DISTINCT FROM NEW.status) EXECUTE FUNCTION ap.notify_run_status();

CREATE FUNCTION ap.notify_approvals() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  PERFORM pg_notify(
    'notifications',
    json_build_object('t', 'approval.' || NEW.status::text, 'id', NEW.id, 'kind', NEW.kind::text, 'subject', NEW.subject_id)::text
  );
  RETURN NULL;
END $$;
CREATE TRIGGER approvals_notify AFTER INSERT OR UPDATE OF status ON ap.approvals
  FOR EACH ROW EXECUTE FUNCTION ap.notify_approvals();

-- ============================================================
-- 18. 默认配置与内置因子种子数据
-- ============================================================
INSERT INTO ap.app_settings (key, value) VALUES
  ('approval.allow_self', 'true'::jsonb),
  ('approval.ttl_hours', '168'::jsonb),
  ('guards.daily_trial_cap', '200'::jsonb),
  ('llm.daily_usd_cap', '50.0'::jsonb)
ON CONFLICT (key) DO NOTHING;

INSERT INTO ap.factors (name, kind, family, description, status, created_by) VALUES
  ('ep',       'builtin', 'value',      '盈利收益率（归母净利润/总市值）',         'production', 'system:seed'),
  ('bp',       'builtin', 'value',      '账面市值比（净资产/总市值）',             'production', 'system:seed'),
  ('roe',      'builtin', 'quality',    '净资产收益率（TTM）',                     'production', 'system:seed'),
  ('mom_12_1', 'builtin', 'momentum',   '12-1 月中期动量',                         'production', 'system:seed'),
  ('rev_1m',   'builtin', 'reversal',   '1 个月短期反转',                          'production', 'system:seed'),
  ('lowvol',   'builtin', 'volatility', '低波动（20 日收益标准差取负）',           'production', 'system:seed'),
  ('lowturn',  'builtin', 'liquidity',  '低换手（20 日均换手率取负）',             'production', 'system:seed'),
  ('size',     'builtin', 'size',       '小市值（对数流通市值取负）',              'production', 'system:seed'),
  ('mom_20',   'builtin', 'momentum',   '20 日动量',                               'production', 'system:seed'),
  ('vol_20',   'builtin', 'volatility', '20 日波动率',                             'production', 'system:seed')
ON CONFLICT (name) DO NOTHING;

INSERT INTO ap.factor_events (factor_id, event, from_status, to_status, actor, reason)
SELECT id, 'created', NULL, status, 'system:seed', '初始内置因子种子'
FROM ap.factors
WHERE created_by = 'system:seed';

-- ============================================================
-- 19. 角色与列级权限收紧（§0、§2.6、§4.1、§10.8）
-- ============================================================
DO $$
BEGIN
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ap_app') THEN
    CREATE ROLE ap_app NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ap_tools') THEN
    CREATE ROLE ap_tools NOLOGIN;
  END IF;
  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ap_readonly') THEN
    CREATE ROLE ap_readonly NOLOGIN;
  END IF;
EXCEPTION WHEN insufficient_privilege THEN
  RAISE NOTICE '跳过角色创建（当前数据库用户无 CREATEROLE 权限）';
END $$;

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ap_app') THEN
    GRANT USAGE ON SCHEMA ap, lg TO ap_app, ap_tools, ap_readonly;
    GRANT CREATE ON SCHEMA lg TO ap_app, ap_tools;

    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA ap TO ap_app, ap_tools;
    GRANT SELECT ON ALL TABLES IN SCHEMA ap TO ap_readonly;
    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA ap TO ap_app, ap_tools;
    GRANT SELECT ON ALL SEQUENCES IN SCHEMA ap TO ap_readonly;

    -- 只追加表回收 UPDATE/DELETE/TRUNCATE
    REVOKE UPDATE, DELETE, TRUNCATE ON ap.trials, ap.hypothesis_trials, ap.factor_events,
      ap.audit_log, ap.trades, ap.oms_events, ap.data_snapshots, ap.splits
      FROM ap_app, ap_tools, ap_readonly;

    -- G4：ap_tools 绝对禁止修改 approvals 决策列，仅允许更新 interrupt_id 与调用 expire_approval
    REVOKE UPDATE, DELETE ON ap.approvals FROM ap_tools;
    GRANT UPDATE (interrupt_id) ON ap.approvals TO ap_tools;
    REVOKE ALL ON FUNCTION ap.expire_approval(text, timestamptz) FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION ap.expire_approval(text, timestamptz) TO ap_app, ap_tools;

    -- kill-switch：ap_tools 只能通过 engage_kill_switch 触发，不能解除
    REVOKE INSERT, UPDATE, DELETE ON ap.kill_switch_state FROM ap_tools;
    REVOKE ALL ON FUNCTION ap.engage_kill_switch(text, text, text) FROM PUBLIC;
    GRANT EXECUTE ON FUNCTION ap.engage_kill_switch(text, text, text) TO ap_app, ap_tools;
  END IF;
END $$;
