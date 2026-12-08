BEGIN;

-- A dated source receipt is independent of games or results already in PostgreSQL.
CREATE TABLE public.nba_schedule_days (
    game_date date PRIMARY KEY,
    et_start timestamptz NOT NULL,
    et_end timestamptz NOT NULL,
    attempted_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    verified_at timestamptz,
    state text NOT NULL CHECK (state IN ('verified','unverified')),
    reason text NOT NULL,
    board jsonb,
    identities jsonb,
    CHECK (state <> 'verified' OR
           (verified_at IS NOT NULL AND board IS NOT NULL AND identities IS NOT NULL)),
    CHECK (et_end-et_start BETWEEN interval '23 hours' AND interval '25 hours'),
    CHECK ((et_start AT TIME ZONE 'UTC')::date=game_date),
    CHECK ((et_end AT TIME ZONE 'UTC')::date=game_date+1),
    CHECK (board IS NULL OR jsonb_typeof(board) = 'object'),
    CHECK (identities IS NULL OR jsonb_typeof(identities) = 'object')
);
ALTER TABLE public.nba_schedule_days ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.nba_schedule_days FROM PUBLIC, anon, authenticated, courtvision_app,
    courtvision_ingest, courtvision_predict, courtvision_reconcile, courtvision_player_ingest;
GRANT SELECT, INSERT, UPDATE ON public.nba_schedule_days TO courtvision_ingest;
CREATE POLICY schedule_days_ingest ON public.nba_schedule_days TO courtvision_ingest
    USING (true) WITH CHECK (true);

CREATE VIEW public.nba_schedule_readiness WITH (security_barrier=true) AS
SELECT d.game_date, d.et_start, d.et_end, d.attempted_at, d.verified_at, d.state, d.reason, d.board,
       (d.state='verified' AND d.identities = actual.identities) AS ready
FROM public.nba_schedule_days d
CROSS JOIN LATERAL (
    SELECT COALESCE(jsonb_object_agg(g.game_id, jsonb_build_array(
        to_char(g.tipoff_utc AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
        g.home_team_id, g.away_team_id)), '{}'::jsonb) AS identities
    FROM public.nba_games g
    WHERE g.tipoff_utc >= d.et_start AND g.tipoff_utc < d.et_end
      AND (g.status NOT IN ('canceled','postponed') OR d.identities ? g.game_id)
) actual;
REVOKE ALL ON public.nba_schedule_readiness FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.nba_schedule_readiness TO courtvision_ingest, courtvision_predict,
    courtvision_reconcile, courtvision_player_ingest;

-- Fail installation if a pre-existing credential role has administrative
-- attributes or inherits another role. Incoming pooler memberships are retained.
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_roles r WHERE r.rolname IN (
            'courtvision_app','courtvision_ingest','courtvision_reconcile',
            'courtvision_player_ingest','courtvision_predict'
        ) AND (r.rolsuper OR r.rolcreatedb OR r.rolcreaterole OR r.rolreplication OR
               r.rolbypassrls OR r.rolinherit OR
               EXISTS (SELECT 1 FROM pg_auth_members m WHERE m.member=r.oid))
    ) THEN
        RAISE EXCEPTION 'CourtVision role has unexpected administrative attributes or memberships';
    END IF;
END $$;

CREATE VIEW public.nba_schedule_coverage WITH (security_barrier=true) AS
SELECT game_date, verified_at, ready FROM public.nba_schedule_readiness;
REVOKE ALL ON public.nba_schedule_coverage FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.nba_schedule_coverage TO courtvision_app;

CREATE OR REPLACE VIEW public.nba_player_verified_days WITH (security_barrier=true) AS
SELECT r.game_date
FROM public.nba_reconciliation_days r JOIN public.nba_schedule_readiness d USING (game_date)
WHERE r.verified_at IS NOT NULL AND r.issues=0 AND d.ready;

CREATE OR REPLACE FUNCTION public.note_nba_reconciliation_day(p_day date, p_issues integer)
RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
    INSERT INTO public.nba_reconciliation_days
        (game_date,attempted_at,verified_at,provider_state,issues)
    SELECT p_day,now(),CASE WHEN valid THEN now() END,
           CASE WHEN valid THEN 'checked' ELSE 'unavailable' END,
           CASE WHEN valid THEN p_issues END
    FROM (SELECT p_issues IS NOT NULL AND EXISTS (
        SELECT 1 FROM public.nba_schedule_readiness WHERE game_date=p_day AND ready
    ) AS valid) evidence
    ON CONFLICT (game_date) DO UPDATE SET
        attempted_at=EXCLUDED.attempted_at,
        verified_at=COALESCE(EXCLUDED.verified_at,nba_reconciliation_days.verified_at),
        provider_state=EXCLUDED.provider_state,
        issues=COALESCE(EXCLUDED.issues,nba_reconciliation_days.issues);
$$;

CREATE TABLE public.nba_worker_runs (
    run_id uuid PRIMARY KEY,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    state text NOT NULL DEFAULT 'running' CHECK (state IN ('running','complete','incomplete','failed')),
    stages jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(stages)='object')
);
CREATE INDEX nba_worker_runs_recent ON public.nba_worker_runs (started_at DESC);
ALTER TABLE public.nba_worker_runs ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.nba_worker_runs FROM PUBLIC, anon, authenticated, courtvision_app,
    courtvision_ingest, courtvision_predict, courtvision_reconcile, courtvision_player_ingest;
GRANT SELECT, INSERT, UPDATE ON public.nba_worker_runs TO courtvision_ingest;
GRANT SELECT ON public.nba_worker_runs TO courtvision_app;
CREATE POLICY worker_runs_ingest ON public.nba_worker_runs TO courtvision_ingest USING (true) WITH CHECK (true);
CREATE POLICY worker_runs_app ON public.nba_worker_runs FOR SELECT TO courtvision_app USING (true);

-- The rollback switch controls the publisher, never the database guard.
CREATE OR REPLACE FUNCTION public.guard_automatic_prediction_insert() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
DECLARE g public.nba_games%ROWTYPE;
DECLARE slate_day date;
BEGIN
    SELECT * INTO g FROM public.nba_games WHERE game_id=NEW.game_id FOR SHARE;
    IF NOT FOUND OR g.status <> 'scheduled' OR g.tipoff_utc IS NULL
        OR NEW.tipoff_utc IS DISTINCT FROM g.tipoff_utc
        OR clock_timestamp() >= g.tipoff_utc OR NEW.created_at > clock_timestamp()
        OR EXISTS (SELECT 1 FROM public.nba_reconciliation_queue q
                   WHERE q.game_id=g.game_id AND q.reconciled_at IS NOT NULL)
    THEN
        RAISE EXCEPTION 'canonical game is no longer eligible' USING ERRCODE='23514';
    END IF;
    SELECT d.game_date INTO slate_day FROM public.nba_schedule_readiness d
    WHERE d.ready AND g.tipoff_utc >= d.et_start AND g.tipoff_utc < d.et_end
      AND d.verified_at BETWEEN clock_timestamp()-interval '10 minutes' AND clock_timestamp();
    IF NOT FOUND THEN
        RAISE EXCEPTION 'canonical game needs a fresh slate receipt' USING ERRCODE='23514';
    END IF;
    IF TG_TABLE_NAME='predictions' THEN
        IF (NEW.home_team_id, NEW.away_team_id) IS DISTINCT FROM (g.home_team_id, g.away_team_id)
           OR NEW.game_date IS DISTINCT FROM slate_day
        THEN
            RAISE EXCEPTION 'prediction identity differs from canonical game' USING ERRCODE='23514';
        END IF;
    ELSIF NEW.team_id NOT IN (g.home_team_id, g.away_team_id) THEN
        RAISE EXCEPTION 'projection team differs from canonical game' USING ERRCODE='23514';
    END IF;
    RETURN NEW;
END $$;

-- Revoke both table-level and legacy column-level write privileges.
REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON public.predictions FROM courtvision_app;
REVOKE INSERT (game_id,game_date,tipoff_utc,home_team_id,home_team,away_team_id,away_team,
    predicted_winner,home_win_probability,away_win_probability,win_probability,created_at,model_version,rating_source),
    UPDATE (actual_winner,completed_at) ON public.predictions FROM courtvision_app;
REVOKE EXECUTE ON FUNCTION public.verify_recovered_game(bigint,text,text,text,timestamptz),
    public.grade_recovered_prediction(bigint,text,integer,integer,integer,text)
    FROM PUBLIC, anon, authenticated, courtvision_app, courtvision_ingest, courtvision_predict,
         courtvision_reconcile, courtvision_player_ingest;

-- Archived rows remain immutable. The owner records identity after reviewing
-- the archival matchup and the independently verified canonical game.
CREATE OR REPLACE FUNCTION public.verify_recovered_game(
    p_recovery_id bigint, p_game_id text, p_home_team_id text, p_away_team_id text, p_tipoff_utc timestamptz
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE r public.predictions_recovered%ROWTYPE;
BEGIN
    SELECT * INTO r FROM public.predictions_recovered WHERE recovery_id=p_recovery_id FOR UPDATE;
    IF NOT FOUND OR r.verified_at IS NOT NULL THEN
        RAISE EXCEPTION 'no unverified archived prediction';
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM public.nba_games g
        JOIN public.nba_schedule_readiness d ON d.game_date=r.game_date AND d.ready
        WHERE g.game_id=p_game_id AND g.status IN ('scheduled','live','final')
          AND (g.home_team_id,g.away_team_id,g.tipoff_utc)=(p_home_team_id,p_away_team_id,p_tipoff_utc)
          AND g.tipoff_utc >= d.et_start AND g.tipoff_utc < d.et_end
          AND r.created_at < g.tipoff_utc
    ) THEN
        RAISE EXCEPTION 'archived prediction requires matching canonical identity';
    END IF;
    UPDATE public.predictions_recovered
    SET game_id=p_game_id, home_team_id=p_home_team_id, away_team_id=p_away_team_id,
        verified_tipoff_utc=p_tipoff_utc, verified_at=clock_timestamp()
    WHERE recovery_id=p_recovery_id;
END $$;

-- The canonical settlement RPC remains the only worker grading path.
CREATE OR REPLACE FUNCTION public.grade_recovered_prediction(
    p_recovery_id bigint, p_actual_winner_id text, p_home_score integer, p_away_score integer,
    p_game_status integer, p_result_source text
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,public AS $$
DECLARE outcome text;
BEGIN
    IF p_game_status IS DISTINCT FROM 3 OR NOT EXISTS (
        SELECT 1 FROM public.predictions_recovered r
        JOIN public.nba_reconciliation_games g USING (game_id)
        WHERE r.recovery_id=p_recovery_id
          AND (g.winner,g.final_home_score,g.final_away_score,g.result_source)=
              (p_actual_winner_id,p_home_score,p_away_score,p_result_source)
    ) THEN
        RAISE EXCEPTION 'archived result requires matching canonical final evidence';
    END IF;
    outcome := public.settle_canonical_prediction('recovered',p_recovery_id::text);
    IF outcome NOT IN ('settled','already_settled') THEN
        RAISE EXCEPTION 'canonical settlement rejected archived prediction: %', outcome;
    END IF;
END $$;

CREATE VIEW public.prediction_history_display WITH (security_invoker=true) AS
SELECT h.*,
    CASE WHEN g.status='canceled' THEN 'canceled'
         WHEN g.status='postponed' THEN 'postponed'
         WHEN h.actual_winner IS NOT NULL THEN 'settled'
         WHEN g.status IN ('scheduled','live') THEN
             CASE WHEN g.status='live' OR g.tipoff_utc > statement_timestamp() THEN 'pending'
                  ELSE 'unresolved' END
         ELSE 'unresolved' END AS settlement_status
FROM public.prediction_history_all h LEFT JOIN public.nba_games g USING (game_id);
REVOKE ALL ON public.prediction_history_display FROM PUBLIC, anon, authenticated;
GRANT SELECT ON public.prediction_history_display TO courtvision_app;

CREATE OR REPLACE VIEW public.prediction_accuracy WITH (security_invoker=true) AS
SELECT count(*) AS total_predictions,
       count(*) FILTER (WHERE settlement_status='settled') AS completed,
       count(*) FILTER (WHERE settlement_status IN ('pending','unresolved','postponed')) AS pending,
       count(*) FILTER (WHERE settlement_status='settled' AND correct) AS correct,
       count(*) FILTER (WHERE settlement_status='settled' AND correct IS FALSE) AS incorrect,
       round((count(*) FILTER (WHERE settlement_status='settled' AND correct))::numeric
             / NULLIF(count(*) FILTER (WHERE settlement_status='settled'), 0), 4) AS accuracy
FROM public.prediction_history_display;

COMMIT;
