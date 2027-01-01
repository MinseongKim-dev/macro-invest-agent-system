-- Single store for ingested macro data.
--
-- One row per ingestion run (a "snapshot"). The daily GitHub Actions job
-- (.github/workflows/daily-ingest.yml) writes here through
-- src/agent/adapters/repositories/supabase_feature_store.py, and
-- .github/workflows/data-freshness.yml reads max(ingested_at) from it.
--
-- Idempotent: safe to run on a database where an earlier SupabaseFeatureStore
-- (create_tables, now removed) already created the same table.

CREATE TABLE IF NOT EXISTS public.feature_snapshots (
    snapshot_id     TEXT PRIMARY KEY,
    country         TEXT NOT NULL,
    source_id       TEXT NOT NULL,
    ingested_at     TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    features_count  INTEGER NOT NULL CHECK (features_count >= 0),
    features_json   JSONB NOT NULL CHECK (jsonb_typeof(features_json) = 'array')
);

CREATE INDEX IF NOT EXISTS idx_snapshots_country_ingested
    ON public.feature_snapshots (country, ingested_at DESC);

COMMENT ON TABLE public.feature_snapshots IS
    'One row per macro ingestion run; features_json holds the MacroFeature list.';

-- Supabase exposes the public schema over its REST API. Row level security
-- with no policies keeps the anon and authenticated roles out; the ingestion
-- job connects as the database owner, which is not affected.
ALTER TABLE public.feature_snapshots ENABLE ROW LEVEL SECURITY;
