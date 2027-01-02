-- Point-in-time macro observations.
--
-- One row per (series, reference period, publication date). When a source
-- revises a value, the revision is a NEW row with a later realtime_start, so
-- the value that was known on any past day can be recovered. This is what
-- lets backtests use only data that was public at the time.
--
-- Written by src/pipelines/ingestion/point_in_time.py (daily ingest and the
-- manual ALFRED backfill workflow). Idempotent.

CREATE TABLE IF NOT EXISTS public.macro_observations (
    series_id         TEXT NOT NULL,
    source            TEXT NOT NULL,
    observation_date  DATE NOT NULL,
    realtime_start    DATE NOT NULL,
    value             DOUBLE PRECISION NOT NULL,
    indicator_type    TEXT NOT NULL,
    country           TEXT NOT NULL DEFAULT 'US',
    ingested_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (series_id, source, observation_date, realtime_start)
);

CREATE INDEX IF NOT EXISTS idx_macro_observations_indicator
    ON public.macro_observations (indicator_type, observation_date DESC);

COMMENT ON TABLE public.macro_observations IS
    'Macro values with the date each value was first published (realtime_start); revisions are new rows.';
COMMENT ON COLUMN public.macro_observations.realtime_start IS
    'First day this value was publicly known (FRED/ALFRED real-time period start).';

-- Same policy as feature_snapshots: not readable over Supabase's REST API.
ALTER TABLE public.macro_observations ENABLE ROW LEVEL SECURITY;

-- Values of one series as they were known on p_as_of: for each reference
-- period, the newest value published on or before that day.
CREATE OR REPLACE FUNCTION public.macro_observations_as_of(
    p_series_id TEXT,
    p_as_of     DATE,
    p_source    TEXT DEFAULT 'fred'
)
RETURNS TABLE (observation_date DATE, value DOUBLE PRECISION, realtime_start DATE)
LANGUAGE sql
STABLE
AS $$
    SELECT DISTINCT ON (o.observation_date)
           o.observation_date, o.value, o.realtime_start
    FROM public.macro_observations AS o
    WHERE o.series_id = p_series_id
      AND o.source = p_source
      AND o.realtime_start <= p_as_of
    ORDER BY o.observation_date, o.realtime_start DESC
$$;

-- Keep the function off the REST API too (Supabase grants functions to its
-- API roles by default; those roles do not exist in plain PostgreSQL).
REVOKE EXECUTE ON FUNCTION public.macro_observations_as_of(TEXT, DATE, TEXT) FROM PUBLIC;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'anon') THEN
        EXECUTE 'REVOKE EXECUTE ON FUNCTION public.macro_observations_as_of(TEXT, DATE, TEXT) FROM anon, authenticated';
    END IF;
END
$$;
