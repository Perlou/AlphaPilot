-- M9: 多 strategy_version 并行模拟盘 A/B 对比（specs/2026-12-15-m9-parallel-paper-ab-design.md）

ALTER TABLE ap.paper_accounts
  ADD COLUMN IF NOT EXISTS pin_strategy_version boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS ap.paper_ab_experiments (
  id                    text PRIMARY KEY CHECK (id LIKE 'ab\_%'),
  name                  text NOT NULL,
  champion_account_id   text NOT NULL REFERENCES ap.paper_accounts(id),
  challenger_account_id text NOT NULL REFERENCES ap.paper_accounts(id),
  champion_sv_id        text NOT NULL REFERENCES ap.strategy_versions(id),
  challenger_sv_id      text NOT NULL REFERENCES ap.strategy_versions(id),
  mode                  text NOT NULL CHECK (mode IN ('forward', 'replay')),
  status                text NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'completed', 'archived')),
  notes                 text NOT NULL DEFAULT '',
  created_by            text NOT NULL,
  created_at            timestamptz NOT NULL DEFAULT now(),
  updated_at            timestamptz NOT NULL DEFAULT now(),
  CHECK (champion_account_id <> challenger_account_id)
);

CREATE INDEX IF NOT EXISTS idx_paper_ab_experiments_status
  ON ap.paper_ab_experiments (status, created_at DESC);
