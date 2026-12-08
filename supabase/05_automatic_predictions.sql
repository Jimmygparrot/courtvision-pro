BEGIN;

-- Apply after 01-04. Seed audited canonical results and player coverage first.
-- Provision courtvision_predict using verify-full TLS. Preview the worker,
-- then activate this singleton and COURTVISION_AUTOMATIC_PREDICTIONS in the
-- app and Actions. Activation reserves new prediction inserts for the worker.
CREATE TABLE public.nba_prediction_config (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    active boolean NOT NULL DEFAULT false
);
INSERT INTO public.nba_prediction_config DEFAULT VALUES;

CREATE TABLE public.nba_prediction_runs (
    run_id uuid PRIMARY KEY,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    state text NOT NULL DEFAULT 'running' CHECK (state IN ('running','complete','incomplete','failed')),
    summary jsonb NOT NULL DEFAULT '{}'::jsonb
);
CREATE INDEX nba_prediction_runs_recent ON public.nba_prediction_runs (started_at DESC);
CREATE TABLE public.nba_prediction_attempts (
    game_id text PRIMARY KEY REFERENCES public.nba_games (game_id),
    run_id uuid NOT NULL REFERENCES public.nba_prediction_runs (run_id),
    checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    winner_state text NOT NULL,
    player_state text NOT NULL,
    details jsonb NOT NULL
);

CREATE TABLE public.nba_prediction_inputs (
    game_id text PRIMARY KEY REFERENCES public.predictions (game_id),
    run_id uuid NOT NULL REFERENCES public.nba_prediction_runs (run_id),
    manifest jsonb NOT NULL CHECK (jsonb_typeof(manifest) = 'object')
);
CREATE TABLE public.nba_player_predictions (
    game_id text REFERENCES public.nba_games (game_id),
    player_id bigint CHECK (player_id > 0),
    team_id text NOT NULL,
    player_name text NOT NULL,
    created_at timestamptz NOT NULL,
    tipoff_utc timestamptz NOT NULL CHECK (created_at < tipoff_utc),
    model_version text NOT NULL,
    projected_minutes integer NOT NULL CHECK (projected_minutes BETWEEN 15 AND 48),
    points double precision NOT NULL CHECK (points >= 0 AND points < 'Infinity'::double precision),
    rebounds double precision NOT NULL CHECK (rebounds >= 0 AND rebounds < 'Infinity'::double precision),
    assists double precision NOT NULL CHECK (assists >= 0 AND assists < 'Infinity'::double precision),
    pra double precision GENERATED ALWAYS AS (points + rebounds + assists) STORED,
    run_id uuid NOT NULL REFERENCES public.nba_prediction_runs (run_id),
    manifest jsonb NOT NULL CHECK (jsonb_typeof(manifest) = 'object'),
    PRIMARY KEY (game_id, player_id)
);
CREATE INDEX nba_player_predictions_by_player ON public.nba_player_predictions (player_id, tipoff_utc DESC);

CREATE FUNCTION public.automatic_snapshot_immutable() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    RAISE EXCEPTION 'automatic prediction inputs and projections are immutable';
END $$;
CREATE TRIGGER prediction_inputs_immutable BEFORE UPDATE OR DELETE ON public.nba_prediction_inputs
FOR EACH ROW EXECUTE FUNCTION public.automatic_snapshot_immutable();
CREATE TRIGGER player_predictions_immutable BEFORE UPDATE OR DELETE ON public.nba_player_predictions
FOR EACH ROW EXECUTE FUNCTION public.automatic_snapshot_immutable();

CREATE FUNCTION public.guard_automatic_prediction_insert() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    IF (SELECT active FROM public.nba_prediction_config) THEN
        IF current_user = 'courtvision_app' THEN
            RAISE EXCEPTION 'automatic predictions are published by the scheduled worker' USING ERRCODE='23514';
        END IF;
        IF NOT EXISTS (
            SELECT 1 FROM public.nba_games g WHERE g.game_id = NEW.game_id
              AND g.status = 'scheduled' AND g.tipoff_utc = NEW.tipoff_utc
              AND clock_timestamp() < g.tipoff_utc
              AND NOT EXISTS (SELECT 1 FROM public.nba_reconciliation_queue q
                              WHERE q.game_id=g.game_id AND q.reconciled_at IS NOT NULL)
        ) THEN
            RAISE EXCEPTION 'canonical game is no longer eligible' USING ERRCODE='23514';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER automatic_prediction_insert BEFORE INSERT ON public.predictions
FOR EACH ROW EXECUTE FUNCTION public.guard_automatic_prediction_insert();
CREATE TRIGGER automatic_projection_insert BEFORE INSERT ON public.nba_player_predictions
FOR EACH ROW EXECUTE FUNCTION public.guard_automatic_prediction_insert();

CREATE FUNCTION public.publish_automatic_prediction(
    p_run uuid, p_id text, p_tipoff timestamptz, p_home text, p_away text, p_day date,
    p_observed_at timestamptz, p_winner jsonb, p_players jsonb
) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    g public.nba_games%ROWTYPE;
    stamp timestamptz;
    winner_state text := 'not_requested';
    player_count integer := 0;
    inserted_id text;
BEGIN
    IF NOT (SELECT active FROM public.nba_prediction_config) THEN
        RETURN jsonb_build_object('state','inactive');
    END IF;
    -- Serialize same-game publishers before acquiring the canonical row lock.
    PERFORM pg_advisory_xact_lock(hashtextextended('automatic_prediction:' || p_id, 0));
    SELECT * INTO g FROM public.nba_games WHERE game_id=p_id FOR SHARE;
    IF NOT FOUND THEN RETURN jsonb_build_object('state','not_pregame'); END IF;
    PERFORM 1 FROM public.nba_reconciliation_queue WHERE game_id=p_id FOR SHARE;
    stamp := clock_timestamp();
    IF g.status <> 'scheduled' OR g.tipoff_utc IS NULL OR stamp >= g.tipoff_utc
        OR EXISTS (SELECT 1 FROM public.nba_reconciliation_queue WHERE game_id=p_id AND reconciled_at IS NOT NULL)
    THEN RETURN jsonb_build_object('state','not_pregame'); END IF;
    IF (g.tipoff_utc, g.home_team_id, g.away_team_id) IS DISTINCT FROM (p_tipoff, p_home, p_away)
    THEN RETURN jsonb_build_object('state','schedule_changed'); END IF;
    IF p_observed_at IS NULL OR p_observed_at > stamp OR stamp - p_observed_at > interval '10 minutes'
    THEN RETURN jsonb_build_object('state','schedule_observation_expired'); END IF;

    IF p_winner IS NOT NULL THEN
        IF EXISTS (SELECT 1 FROM public.predictions_recovered
                   WHERE game_id=p_id OR (game_date, home_team, away_team) =
                       (p_day, p_winner->>'home_team', p_winner->>'away_team')) THEN
            winner_state := 'already_exists';
        ELSE
            INSERT INTO public.predictions
                (game_id,game_date,tipoff_utc,home_team_id,home_team,away_team_id,away_team,
                 predicted_winner,home_win_probability,away_win_probability,win_probability,
                 created_at,model_version,rating_source)
            VALUES (p_id,p_day,p_tipoff,p_home,p_winner->>'home_team',p_away,p_winner->>'away_team',
                    p_winner->>'predicted_winner',(p_winner->>'home_win_probability')::double precision,
                    (p_winner->>'away_win_probability')::double precision,
                    (p_winner->>'win_probability')::double precision,stamp,
                    p_winner->>'model_version',p_winner->>'rating_source')
            ON CONFLICT DO NOTHING RETURNING game_id INTO inserted_id;
            IF inserted_id IS NOT NULL THEN
                INSERT INTO public.nba_prediction_inputs VALUES (p_id,p_run,p_winner->'manifest');
                winner_state := 'published';
            ELSE winner_state := 'already_exists'; END IF;
        END IF;
    END IF;

    INSERT INTO public.nba_player_predictions
        (game_id,player_id,team_id,player_name,created_at,tipoff_utc,model_version,
         projected_minutes,points,rebounds,assists,run_id,manifest)
    SELECT p_id,p.player_id,p.team_id,p.player_name,stamp,p_tipoff,p.model_version,
           p.projected_minutes,p.points,p.rebounds,p.assists,p_run,p.manifest
    FROM jsonb_to_recordset(COALESCE(p_players,'[]'::jsonb)) AS p(
        player_id bigint, team_id text, player_name text, model_version text,
        projected_minutes integer, points double precision, rebounds double precision,
        assists double precision, manifest jsonb
    )
    WHERE p.team_id IN (p_home,p_away)
    ON CONFLICT DO NOTHING;
    GET DIAGNOSTICS player_count = ROW_COUNT;
    RETURN jsonb_build_object('state','ok','winner',winner_state,'players_written',player_count);
EXCEPTION WHEN check_violation THEN
    IF clock_timestamp() >= p_tipoff THEN RETURN jsonb_build_object('state','not_pregame'); END IF;
    RAISE;
END $$;

CREATE VIEW public.nba_prediction_team_inputs WITH (security_barrier=true) AS
SELECT g.game_id,g.tipoff_utc,g.status,g.home_team_id,g.away_team_id,
       q.reconciled_at,q.result_source,q.home_score,q.away_score,
       CASE WHEN q.last_state IN ('mapping_mismatch','conflicting_final','invalid_final')
         OR (g.home_score IS NOT NULL AND q.home_score IS NOT NULL
             AND (g.home_score,g.away_score) IS DISTINCT FROM (q.home_score,q.away_score))
         THEN true ELSE false END AS disputed
FROM public.nba_games g LEFT JOIN public.nba_reconciliation_queue q USING (game_id)
WHERE g.game_id LIKE '002%';

CREATE VIEW public.nba_automatic_winner_predictions WITH (security_invoker=true) AS
SELECT p.*, i.manifest, g.status AS canonical_status, g.tipoff_utc AS canonical_tipoff
FROM public.predictions p JOIN public.nba_prediction_inputs i USING (game_id)
JOIN public.nba_games g USING (game_id) WHERE p.created_at < g.tipoff_utc;

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='courtvision_predict') THEN
        CREATE ROLE courtvision_predict LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
            NOBYPASSRLS NOINHERIT CONNECTION LIMIT 4;
    END IF;
END $$;
ALTER ROLE courtvision_predict SET statement_timeout='30s';
GRANT USAGE ON SCHEMA public TO courtvision_predict;

REVOKE ALL ON public.nba_prediction_config, public.nba_prediction_runs, public.nba_prediction_attempts,
    public.nba_prediction_inputs, public.nba_player_predictions, public.nba_prediction_team_inputs,
    public.nba_automatic_winner_predictions FROM PUBLIC, anon, authenticated, courtvision_app, courtvision_predict;
ALTER TABLE public.nba_prediction_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.nba_prediction_runs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.nba_prediction_attempts ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.nba_prediction_inputs ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.nba_player_predictions ENABLE ROW LEVEL SECURITY;

CREATE POLICY prediction_config_read ON public.nba_prediction_config FOR SELECT
    TO courtvision_app,courtvision_predict USING (true);
CREATE POLICY prediction_runs_read ON public.nba_prediction_runs FOR SELECT TO courtvision_app USING (true);
CREATE POLICY prediction_runs_worker ON public.nba_prediction_runs TO courtvision_predict USING (true) WITH CHECK (true);
CREATE POLICY prediction_attempts_read ON public.nba_prediction_attempts FOR SELECT TO courtvision_app USING (true);
CREATE POLICY prediction_attempts_worker ON public.nba_prediction_attempts TO courtvision_predict USING (true) WITH CHECK (true);
CREATE POLICY prediction_inputs_read ON public.nba_prediction_inputs FOR SELECT TO courtvision_app,courtvision_predict USING (true);
CREATE POLICY player_predictions_read ON public.nba_player_predictions FOR SELECT TO courtvision_app,courtvision_predict USING (true);
CREATE POLICY predict_canonical_read ON public.nba_games FOR SELECT TO courtvision_predict USING (true);
CREATE POLICY predict_existing_read ON public.predictions FOR SELECT TO courtvision_predict USING (true);
CREATE POLICY predict_recovered_read ON public.predictions_recovered FOR SELECT TO courtvision_predict USING (true);
CREATE POLICY predict_player_config_read ON public.nba_player_stats_config FOR SELECT TO courtvision_predict USING (true);
CREATE POLICY predict_player_boxes_read ON public.nba_player_boxes FOR SELECT TO courtvision_predict USING (true);
CREATE POLICY predict_player_lines_read ON public.nba_player_game_lines FOR SELECT TO courtvision_predict USING (true);
CREATE POLICY predict_player_coverage_read ON public.nba_player_coverage FOR SELECT TO courtvision_predict USING (true);
CREATE POLICY predict_reconciliation_config_read ON public.nba_reconciliation_config FOR SELECT TO courtvision_predict USING (true);

GRANT SELECT ON public.nba_prediction_config,public.nba_prediction_runs,public.nba_prediction_attempts,
    public.nba_prediction_inputs,public.nba_player_predictions TO courtvision_app,courtvision_predict;
GRANT SELECT ON public.nba_automatic_winner_predictions TO courtvision_app;
GRANT SELECT,INSERT,UPDATE ON public.nba_prediction_runs,public.nba_prediction_attempts TO courtvision_predict;
GRANT SELECT ON public.nba_games,public.predictions,public.predictions_recovered,
    public.nba_reconciliation_config,public.nba_prediction_team_inputs,public.nba_player_stats_config,
    public.nba_expected_player_boxes,public.nba_player_verified_days,public.nba_player_schedule_gaps,
    public.nba_player_boxes,public.nba_player_game_lines,public.nba_player_coverage TO courtvision_predict;

REVOKE ALL ON FUNCTION public.publish_automatic_prediction(uuid,text,timestamptz,text,text,date,timestamptz,jsonb,jsonb),
    public.automatic_snapshot_immutable(),public.guard_automatic_prediction_insert()
    FROM PUBLIC, anon, authenticated, courtvision_app;
GRANT EXECUTE ON FUNCTION public.publish_automatic_prediction(uuid,text,timestamptz,text,text,date,timestamptz,jsonb,jsonb)
    TO courtvision_predict;
COMMIT;
