BEGIN;

-- Install after migrations 01-03. As owner, configure coverage_start to
-- the audited season/sample start. Backfill canonical games and run Phase 2
-- coverage verification from that date before enabling this app backend.
-- Use scripts/refresh_verified_players.py for a write-free preview and
-- --apply to publish with the restricted courtvision_player_ingest role.
-- Configure COURTVISION_PLAYER_DB_* (including the verify-full CA).
-- Once the preview and audit pass, set active=true in this table, enable
-- COURTVISION_VERIFIED_PLAYER_STATS in the app environment and set the
-- corresponding Actions repository variable to true. Enabling the worker
-- can precede app cutover to build historical samples. If the app flag
-- stays true with active=false, current projections remain withheld.
-- Use --recheck-from to prioritize an older official correction.
CREATE TABLE public.nba_player_stats_config (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    coverage_start date,
    active boolean NOT NULL DEFAULT false,
    CHECK (NOT active OR coverage_start IS NOT NULL)
);
INSERT INTO public.nba_player_stats_config DEFAULT VALUES;

CREATE VIEW public.nba_expected_player_boxes WITH (security_barrier = true) AS
SELECT g.game_id, g.tipoff_utc, g.home_team_id, g.away_team_id,
       COALESCE(g.home_score, q.home_score) AS home_score,
       COALESCE(g.away_score, q.away_score) AS away_score,
       COALESCE(q.last_state IN ('mapping_mismatch','conflicting_final','invalid_final'), false)
         OR (g.home_score IS NOT NULL AND q.home_score IS NOT NULL
             AND (g.home_score, g.away_score) IS DISTINCT FROM (q.home_score, q.away_score))
         AS disputed
FROM public.nba_games g
LEFT JOIN public.nba_reconciliation_queue q USING (game_id)
WHERE g.game_id LIKE '002%' AND g.tipoff_utc IS NOT NULL AND g.status NOT IN ('canceled','postponed')
  AND (g.status = 'final' OR q.reconciled_at IS NOT NULL);

CREATE VIEW public.nba_player_verified_days WITH (security_barrier = true) AS
SELECT game_date FROM public.nba_reconciliation_days WHERE verified_at IS NOT NULL AND issues=0;

CREATE VIEW public.nba_player_schedule_gaps WITH (security_barrier = true) AS
SELECT g.game_id, g.tipoff_utc
FROM public.nba_games g LEFT JOIN public.nba_reconciliation_queue q USING (game_id)
WHERE g.game_id LIKE '002%' AND g.tipoff_utc IS NOT NULL
  AND g.status NOT IN ('canceled','postponed','final') AND q.reconciled_at IS NULL;

CREATE TABLE public.nba_player_boxes (
    game_id text PRIMARY KEY REFERENCES public.nba_games (game_id),
    state text NOT NULL CHECK (state IN ('pending','verified','unavailable')),
    source text,
    content_hash text,
    canonical_key text,
    checked_at timestamptz,
    verified_at timestamptz,
    next_check_at timestamptz,
    last_error text,
    claim_token uuid,
    claim_until timestamptz,
    CHECK ((claim_token IS NULL) = (claim_until IS NULL)),
    CHECK ((content_hash IS NULL) = (verified_at IS NULL)),
    CHECK (state <> 'verified' OR (source IS NOT NULL AND verified_at IS NOT NULL AND canonical_key IS NOT NULL))
);

CREATE TABLE public.nba_player_game_lines (
    game_id text REFERENCES public.nba_player_boxes (game_id),
    player_id bigint CHECK (player_id > 0),
    team_id text NOT NULL,
    disposition text NOT NULL CHECK (disposition IN ('played','did_not_play')),
    reason text NOT NULL,
    seconds double precision NOT NULL CHECK (seconds >= 0 AND seconds <= 6000),
    stats jsonb NOT NULL CHECK (jsonb_typeof(stats) = 'object'),
    PRIMARY KEY (game_id, player_id),
    CHECK ((disposition = 'played' AND seconds > 0
            AND stats ?& ARRAY['PTS','REB','AST']
            AND jsonb_typeof(stats->'PTS') = 'number' AND (stats->>'PTS') ~ '^[0-9]+$'
            AND jsonb_typeof(stats->'REB') = 'number' AND (stats->>'REB') ~ '^[0-9]+$'
            AND jsonb_typeof(stats->'AST') = 'number' AND (stats->>'AST') ~ '^[0-9]+$')
        OR (disposition = 'did_not_play' AND seconds = 0 AND stats = '{}'::jsonb))
);
CREATE INDEX nba_player_game_lines_player_idx ON public.nba_player_game_lines (player_id, game_id);

CREATE TABLE public.nba_player_coverage (
    season text NOT NULL,
    player_id bigint NOT NULL CHECK (player_id > 0),
    sample_start date NOT NULL,
    verified_through date,
    checked_at timestamptz NOT NULL,
    last_verified_at timestamptz,
    sample_games integer NOT NULL CHECK (sample_games BETWEEN 0 AND 20),
    expected_boxes integer NOT NULL CHECK (expected_boxes >= 0),
    missing_boxes integer NOT NULL CHECK (missing_boxes BETWEEN 0 AND expected_boxes),
    uncovered_days integer NOT NULL CHECK (uncovered_days >= 0),
    latest_appearance date,
    sources text[] NOT NULL,
    revision text NOT NULL,
    ready boolean NOT NULL,
    PRIMARY KEY (season, player_id),
    CHECK (NOT ready OR (last_verified_at IS NOT NULL AND verified_through IS NOT NULL
        AND missing_boxes = 0 AND uncovered_days = 0))
);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'courtvision_player_ingest') THEN
        CREATE ROLE courtvision_player_ingest LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
            NOBYPASSRLS NOINHERIT CONNECTION LIMIT 3;
    END IF;
END $$;
ALTER ROLE courtvision_player_ingest SET statement_timeout = '30s';
GRANT USAGE ON SCHEMA public TO courtvision_player_ingest;
REVOKE ALL ON public.nba_player_stats_config, public.nba_expected_player_boxes,
    public.nba_player_verified_days, public.nba_player_schedule_gaps, public.nba_player_boxes, public.nba_player_game_lines, public.nba_player_coverage
    FROM PUBLIC, anon, authenticated, courtvision_app, courtvision_player_ingest;
ALTER TABLE public.nba_player_stats_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.nba_player_boxes ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.nba_player_game_lines ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.nba_player_coverage ENABLE ROW LEVEL SECURITY;
CREATE POLICY player_stats_config_read ON public.nba_player_stats_config FOR SELECT
    TO courtvision_app, courtvision_player_ingest USING (true);
CREATE POLICY player_boxes_read ON public.nba_player_boxes FOR SELECT TO courtvision_app USING (true);
CREATE POLICY player_lines_read ON public.nba_player_game_lines FOR SELECT TO courtvision_app USING (true);
CREATE POLICY player_coverage_read ON public.nba_player_coverage FOR SELECT TO courtvision_app USING (true);
CREATE POLICY player_boxes_ingest ON public.nba_player_boxes TO courtvision_player_ingest USING (true) WITH CHECK (true);
CREATE POLICY player_lines_ingest ON public.nba_player_game_lines TO courtvision_player_ingest USING (true) WITH CHECK (true);
CREATE POLICY player_coverage_ingest ON public.nba_player_coverage TO courtvision_player_ingest USING (true) WITH CHECK (true);
GRANT SELECT ON public.nba_player_stats_config, public.nba_expected_player_boxes,
    public.nba_player_verified_days, public.nba_player_schedule_gaps, public.nba_player_boxes,
    public.nba_player_game_lines, public.nba_player_coverage TO courtvision_app, courtvision_player_ingest;
GRANT INSERT, UPDATE ON public.nba_player_boxes, public.nba_player_game_lines,
    public.nba_player_coverage TO courtvision_player_ingest;
GRANT DELETE ON public.nba_player_game_lines TO courtvision_player_ingest;

COMMIT;
