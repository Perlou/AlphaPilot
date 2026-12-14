-- AlphaPilot M8 另类数据与 Point-in-Time RAG 表结构（ap schema）
-- 严格遵守 ADR-0001（Postgres Only，不引入外部向量数据库）与诚实性宪章原则六（is_synthetic 全程传播）

CREATE TABLE ap.alt_documents (
  doc_id               text PRIMARY KEY CHECK (doc_id LIKE 'altdoc\_%'),
  doc_type             text NOT NULL CHECK (doc_type IN ('news', 'announcement', 'report')),
  source               text NOT NULL,
  symbol               text,
  title                text NOT NULL,
  body                 text NOT NULL,
  published_at         timestamptz NOT NULL,
  timestamp_precision  text NOT NULL DEFAULT 'exact' CHECK (timestamp_precision IN ('exact', 'date_only')),
  effective_trade_date date,
  is_synthetic         boolean NOT NULL DEFAULT false,
  metadata             jsonb NOT NULL DEFAULT '{}'::jsonb,
  created_at           timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX alt_documents_type_eff_idx ON ap.alt_documents (doc_type, effective_trade_date);
CREATE INDEX alt_documents_symbol_pub_idx ON ap.alt_documents (symbol, published_at);
CREATE INDEX alt_documents_pub_idx ON ap.alt_documents (published_at);

-- 历史另类文档只追加、不可篡改，保障回放与 Point-in-Time 审计可复现
CREATE TRIGGER alt_documents_forbid_mutation
  BEFORE UPDATE OR DELETE ON ap.alt_documents
  FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();

CREATE TABLE ap.alt_chunks (
  chunk_id             text PRIMARY KEY,
  doc_id               text NOT NULL REFERENCES ap.alt_documents(doc_id),
  chunk_index          integer NOT NULL CHECK (chunk_index >= 0),
  title                text NOT NULL DEFAULT '',
  content              text NOT NULL,
  published_at         timestamptz NOT NULL,
  effective_trade_date date,
  symbol               text,
  doc_type             text NOT NULL CHECK (doc_type IN ('news', 'announcement', 'report')),
  is_synthetic         boolean NOT NULL DEFAULT false,
  created_at           timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX alt_chunks_pub_type_idx ON ap.alt_chunks (published_at, doc_type);
CREATE INDEX alt_chunks_symbol_pub_idx ON ap.alt_chunks (symbol, published_at);
CREATE INDEX alt_chunks_eff_idx ON ap.alt_chunks (effective_trade_date);

CREATE TRIGGER alt_chunks_forbid_mutation
  BEFORE UPDATE OR DELETE ON ap.alt_chunks
  FOR EACH ROW EXECUTE FUNCTION ap.forbid_mutation();

CREATE TABLE ap.alt_sentiment_scores (
  doc_id            text NOT NULL REFERENCES ap.alt_documents(doc_id),
  scorer_id         text NOT NULL,
  score             double precision NOT NULL CHECK (score >= -1.0 AND score <= 1.0),
  confidence        double precision NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
  event_tags        jsonb NOT NULL DEFAULT '[]'::jsonb,
  uses_llm          boolean NOT NULL DEFAULT false,
  model_id          text,
  knowledge_cutoff  date,
  scored_at         timestamptz NOT NULL DEFAULT now(),
  PRIMARY KEY (doc_id, scorer_id)
);

CREATE INDEX alt_sentiment_scorer_idx ON ap.alt_sentiment_scores (scorer_id, uses_llm);

DO $$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ap_app') THEN
    GRANT SELECT, INSERT ON ap.alt_documents, ap.alt_chunks TO ap_app, ap_tools;
    GRANT SELECT, INSERT, UPDATE ON ap.alt_sentiment_scores TO ap_app;
    GRANT SELECT ON ap.alt_documents, ap.alt_chunks, ap.alt_sentiment_scores TO ap_readonly, ap_tools;
  END IF;
END $$;
