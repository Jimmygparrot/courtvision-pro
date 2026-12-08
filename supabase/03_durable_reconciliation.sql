BEGIN;

-- Cutover (as project owner, after 01_schema.sql and 02_canonical_nba_games.sql):
-- 1. Provision the courtvision_ingest and courtvision_reconcile passwords out
--    of band. Configure the restricted credentials and verify-full CA in Actions.
-- 2. Publish the verified snapshot (scripts/publish_canonical_games.py --apply)
--    and backfill any earlier unresolved prediction identities from NBA data.
-- 3. Set coverage_start to the first ET day that must be verified. Reconcile any
--    older history separately before treating that baseline as audited.
--    Example: UPDATE public.nba_reconciliation_config
--       SET coverage_start = DATE '2026-12-04' WHERE singleton;
-- 4. Run scripts/settle_predictions.py --canonical-db (read-only preview).
-- 5. Pause scheduling during cutover. Enable enforce_canonical, set the
--    COURTVISION_CANONICAL_SETTLEMENT repository variable to true, then resume.
--    UPDATE public.nba_reconciliation_config SET enforce_canonical = true WHERE singleton;
-- To roll back, stop the worker first. The guard can stay enabled during an
-- outage; an explicitly authorized legacy rollback also disables the guard.
-- Existing results and the queue remain intact in either mode.
CREATE TABLE public.nba_reconciliation_config (
    singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
    coverage_start date,
    enforce_canonical boolean NOT NULL DEFAULT false,
    CHECK (NOT enforce_canonical OR coverage_start IS NOT NULL)
);
INSERT INTO public.nba_reconciliation_config DEFAULT VALUES;

CREATE TABLE public.nba_reconciliation_queue (
    game_id text PRIMARY KEY REFERENCES public.nba_games (game_id),
    enqueued_at timestamptz NOT NULL DEFAULT now(),
    last_attempt_at timestamptz,
    last_state text,
    home_score integer,
    away_score integer,
    result_source text,
    reconciled_at timestamptz,
    CHECK ((home_score IS NULL AND away_score IS NULL AND result_source IS NULL AND reconciled_at IS NULL)
           OR (home_score IS NOT NULL AND away_score IS NOT NULL AND home_score >= 0
               AND away_score >= 0 AND home_score <> away_score AND result_source IS NOT NULL
               AND reconciled_at IS NOT NULL))
);
INSERT INTO public.nba_reconciliation_queue (game_id) SELECT game_id FROM public.nba_games;

CREATE TABLE public.nba_reconciliation_days (
    game_date date PRIMARY KEY,
    attempted_at timestamptz NOT NULL,
    verified_at timestamptz,
    provider_state text NOT NULL CHECK (provider_state IN ('checked', 'unavailable')),
    issues integer CHECK (issues >= 0),
    CHECK ((verified_at IS NULL) = (issues IS NULL))
);

CREATE FUNCTION public.enqueue_nba_game() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    INSERT INTO public.nba_reconciliation_queue (game_id) VALUES (NEW.game_id)
    ON CONFLICT DO NOTHING;
    RETURN NEW;
END $$;
CREATE TRIGGER enqueue_nba_game_trg AFTER INSERT ON public.nba_games
FOR EACH ROW EXECUTE FUNCTION public.enqueue_nba_game();

CREATE FUNCTION public.reconcile_nba_game(
    p_id text, p_espn_id text, p_home text, p_away text, p_home_score integer, p_away_score integer
) RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    g public.nba_games%ROWTYPE;
    q public.nba_reconciliation_queue%ROWTYPE;
    h integer;
    a integer;
    source text;
BEGIN
    SELECT * INTO g FROM public.nba_games WHERE game_id = p_id FOR SHARE;
    IF NOT FOUND THEN RETURN 'missing_game'; END IF;
    SELECT * INTO q FROM public.nba_reconciliation_queue WHERE game_id = p_id FOR UPDATE;
    IF g.status = 'canceled' THEN RETURN 'canceled'; END IF;
    IF g.status = 'postponed' THEN RETURN 'postponed'; END IF;

    IF p_espn_id IS NOT NULL AND (
        g.espn_event_id IS DISTINCT FROM p_espn_id
        OR g.home_team_id IS DISTINCT FROM p_home OR g.away_team_id IS DISTINCT FROM p_away
    ) THEN RETURN 'mapping_mismatch'; END IF;

    IF g.status = 'final' AND g.home_score >= 0 AND g.away_score >= 0 AND g.home_score <> g.away_score THEN
        h := g.home_score; a := g.away_score; source := g.nba_source;
        IF p_espn_id IS NOT NULL AND (h IS DISTINCT FROM p_home_score OR a IS DISTINCT FROM p_away_score)
        THEN RETURN 'conflicting_final'; END IF;
    ELSIF p_espn_id IS NOT NULL AND g.status IN ('scheduled', 'live', 'final') THEN
        h := p_home_score; a := p_away_score; source := 'espn:' || p_espn_id;
    ELSE
        IF q.reconciled_at IS NOT NULL THEN RETURN 'already_reconciled'; END IF;
        RETURN 'awaiting_final';
    END IF;

    IF h IS NULL OR a IS NULL OR h < 0 OR a < 0 OR h = a THEN RETURN 'invalid_final'; END IF;
    IF g.tipoff_utc IS NULL OR now() < g.tipoff_utc + interval '90 minutes' THEN RETURN 'too_early'; END IF;
    IF q.reconciled_at IS NOT NULL THEN
        IF (q.home_score, q.away_score) IS DISTINCT FROM (h, a) THEN RETURN 'conflicting_final'; END IF;
        RETURN 'already_reconciled';
    END IF;
    UPDATE public.nba_reconciliation_queue
       SET home_score = h, away_score = a, result_source = source, reconciled_at = now()
     WHERE game_id = p_id;
    RETURN 'reconciled';
END $$;

CREATE FUNCTION public.note_nba_reconciliation_game(p_id text, p_state text)
RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    UPDATE public.nba_reconciliation_queue SET last_attempt_at = now(), last_state = p_state
    WHERE game_id = p_id AND p_state IN (
        'awaiting_final', 'reconciled', 'already_reconciled', 'canceled', 'postponed',
        'mapping_mismatch', 'conflicting_final', 'invalid_final', 'too_early'
    );
$$;

CREATE FUNCTION public.note_nba_reconciliation_day(p_day date, p_issues integer)
RETURNS void LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    INSERT INTO public.nba_reconciliation_days
        (game_date, attempted_at, verified_at, provider_state, issues)
    VALUES (p_day, now(), CASE WHEN p_issues IS NOT NULL THEN now() END,
            CASE WHEN p_issues IS NULL THEN 'unavailable' ELSE 'checked' END, p_issues)
    ON CONFLICT (game_date) DO UPDATE SET
        attempted_at = EXCLUDED.attempted_at,
        verified_at = COALESCE(EXCLUDED.verified_at, nba_reconciliation_days.verified_at),
        provider_state = EXCLUDED.provider_state,
        issues = COALESCE(EXCLUDED.issues, nba_reconciliation_days.issues);
$$;

CREATE VIEW public.nba_reconciliation_games WITH (security_invoker = true) AS
SELECT g.*,
       q.reconciled_at, q.result_source, q.last_state, q.last_attempt_at, q.home_score AS final_home_score,
       q.away_score AS final_away_score,
       CASE WHEN q.reconciled_at IS NOT NULL
                 AND (g.home_score IS NULL OR g.away_score IS NULL
                      OR (g.home_score, g.away_score) = (q.home_score, q.away_score))
                 AND g.status NOT IN ('canceled', 'postponed')
                 AND COALESCE(q.last_state, '') NOT IN ('mapping_mismatch', 'conflicting_final', 'invalid_final') THEN
           CASE WHEN q.home_score > q.away_score THEN g.home_team_id ELSE g.away_team_id END
       END AS winner
FROM public.nba_games g JOIN public.nba_reconciliation_queue q USING (game_id);

-- Final evidence is immutable and canceled games are never graded. Previously
-- graded rows remain immutable even if a provider later sends a correction.
CREATE FUNCTION public.guard_canonical_prediction_result() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    IF NEW.actual_winner IS DISTINCT FROM OLD.actual_winner AND NEW.actual_winner IS NOT NULL
       AND (SELECT enforce_canonical FROM public.nba_reconciliation_config)
       AND NOT EXISTS (
           SELECT 1 FROM public.nba_reconciliation_games g
           WHERE g.game_id = NEW.game_id AND g.winner = NEW.actual_winner
             AND g.status NOT IN ('canceled', 'postponed')
             AND (g.home_team_id, g.away_team_id) = (NEW.home_team_id, NEW.away_team_id)
             AND NEW.created_at < g.tipoff_utc
             AND NEW.completed_at >= g.tipoff_utc + interval '90 minutes'
             AND (TG_TABLE_NAME <> 'predictions_recovered'
                  OR (g.final_home_score, g.final_away_score) =
                     ((to_jsonb(NEW)->>'final_home_score')::int, (to_jsonb(NEW)->>'final_away_score')::int))
       ) THEN
        RAISE EXCEPTION 'result requires matching canonical final evidence' USING ERRCODE = '23514';
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER canonical_pred_result_trg BEFORE UPDATE OF actual_winner ON public.predictions
FOR EACH ROW EXECUTE FUNCTION public.guard_canonical_prediction_result();
CREATE TRIGGER canonical_recovered_result_trg BEFORE UPDATE OF actual_winner ON public.predictions_recovered
FOR EACH ROW EXECUTE FUNCTION public.guard_canonical_prediction_result();

CREATE FUNCTION public.settle_canonical_prediction(p_kind text, p_key text)
RETURNS text LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    p record;
    g public.nba_reconciliation_games%ROWTYPE;
    changed integer;
BEGIN
    IF p_kind = 'pregame_saved' THEN
        SELECT game_id, home_team_id, away_team_id, created_at, tipoff_utc, actual_winner,
               true AS identity_verified INTO p FROM public.predictions WHERE game_id = p_key FOR UPDATE;
    ELSIF p_kind = 'recovered' AND p_key ~ '^[0-9]{1,18}$' THEN
        SELECT game_id, home_team_id, away_team_id, created_at, verified_tipoff_utc AS tipoff_utc,
               actual_winner, verified_at IS NOT NULL AS identity_verified
          INTO p FROM public.predictions_recovered WHERE recovery_id = p_key::bigint FOR UPDATE;
    ELSE RETURN 'invalid_prediction';
    END IF;
    IF NOT FOUND THEN RETURN 'missing_prediction'; END IF;
    IF NOT p.identity_verified THEN RETURN 'unverified_recovered'; END IF;
    PERFORM 1 FROM public.nba_games WHERE game_id = p.game_id FOR SHARE;
    SELECT * INTO g FROM public.nba_reconciliation_games WHERE game_id = p.game_id;
    IF p.actual_winner IS NOT NULL THEN
        IF g.winner IS NOT NULL AND g.winner <> p.actual_winner THEN RETURN 'settled_conflict'; END IF;
        RETURN 'already_settled';
    END IF;
    IF NOT FOUND THEN RETURN 'missing_game'; END IF;
    IF (g.home_team_id, g.away_team_id) IS DISTINCT FROM (p.home_team_id, p.away_team_id)
    THEN RETURN 'team_mismatch'; END IF;
    IF g.last_state IN ('mapping_mismatch', 'conflicting_final', 'invalid_final')
    THEN RETURN g.last_state; END IF;
    IF g.status = 'canceled' THEN RETURN 'canceled'; END IF;
    IF g.status = 'postponed' THEN RETURN 'postponed'; END IF;
    IF g.winner IS NULL THEN RETURN 'awaiting_final'; END IF;
    IF g.tipoff_utc IS NULL OR p.created_at >= g.tipoff_utc THEN RETURN 'pregame_unverified'; END IF;
    IF now() < greatest(g.tipoff_utc, p.tipoff_utc) + interval '90 minutes' THEN RETURN 'too_early'; END IF;

    IF p_kind = 'pregame_saved' THEN
        UPDATE public.predictions SET actual_winner = g.winner, completed_at = now()
         WHERE game_id = p_key AND actual_winner IS NULL;
    ELSE
        UPDATE public.predictions_recovered
           SET actual_winner = g.winner, completed_at = now(), final_home_score = g.final_home_score,
               final_away_score = g.final_away_score, result_status = 'Final', result_source = g.result_source
         WHERE recovery_id = p_key::bigint AND actual_winner IS NULL;
    END IF;
    GET DIAGNOSTICS changed = ROW_COUNT;
    -- The target is locked above. A zero-row result here was suppressed by a
    -- database policy/trigger, not a concurrent successful settlement.
    IF changed = 0 THEN RETURN 'write_rejected'; END IF;
    RETURN 'settled';
EXCEPTION
    WHEN check_violation OR raise_exception OR insufficient_privilege THEN
        RETURN 'write_rejected';
END $$;

CREATE VIEW public.nba_prediction_backlog WITH (security_invoker = true) AS
SELECT 'pregame_saved'::text AS kind, p.game_id AS prediction_key, p.game_id, p.game_date,
       p.home_team, p.away_team, p.home_team_id, p.away_team_id, p.tipoff_utc, p.created_at, true AS identity_verified
FROM public.predictions p WHERE p.actual_winner IS NULL
UNION ALL
SELECT 'recovered'::text, r.recovery_id::text, r.game_id, r.game_date,
       r.home_team, r.away_team, r.home_team_id, r.away_team_id, r.verified_tipoff_utc, r.created_at,
       r.verified_at IS NOT NULL
FROM public.predictions_recovered r WHERE r.actual_winner IS NULL;

-- Separate credentials for publishing official identities. The publisher
-- cannot set results, verify recovered predictions, or change cutover state.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'courtvision_ingest') THEN
        CREATE ROLE courtvision_ingest LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
            NOBYPASSRLS NOINHERIT CONNECTION LIMIT 3;
    END IF;
END $$;
ALTER ROLE courtvision_ingest SET statement_timeout = '30s';
GRANT USAGE ON SCHEMA public TO courtvision_ingest;
GRANT SELECT, INSERT ON public.nba_games TO courtvision_ingest;
GRANT UPDATE (tipoff_utc, status, home_team_id, away_team_id, nba_source,
    espn_event_id, home_score, away_score) ON public.nba_games TO courtvision_ingest;
CREATE POLICY nba_games_ingest ON public.nba_games TO courtvision_ingest USING (true) WITH CHECK (true);

-- The scheduled worker can read evidence and call the narrow grading
-- functions. It has no direct UPDATE grant on prediction or game tables.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'courtvision_reconcile') THEN
        CREATE ROLE courtvision_reconcile LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION
            NOBYPASSRLS NOINHERIT CONNECTION LIMIT 3;
    END IF;
END $$;
ALTER ROLE courtvision_reconcile SET statement_timeout = '20s';
GRANT USAGE ON SCHEMA public TO courtvision_reconcile;
GRANT SELECT ON public.nba_games, public.predictions, public.predictions_recovered TO courtvision_reconcile;
CREATE POLICY nba_games_reconcile ON public.nba_games FOR SELECT TO courtvision_reconcile USING (true);
CREATE POLICY predictions_reconcile ON public.predictions FOR SELECT TO courtvision_reconcile USING (true);
CREATE POLICY recovered_reconcile ON public.predictions_recovered FOR SELECT TO courtvision_reconcile USING (true);

REVOKE ALL ON public.nba_reconciliation_config, public.nba_reconciliation_queue,
    public.nba_reconciliation_days, public.nba_reconciliation_games, public.nba_prediction_backlog
    FROM PUBLIC, anon, authenticated, courtvision_app, courtvision_ingest, courtvision_reconcile;
ALTER TABLE public.nba_reconciliation_config ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.nba_reconciliation_queue ENABLE ROW LEVEL SECURITY;
ALTER TABLE public.nba_reconciliation_days ENABLE ROW LEVEL SECURITY;
CREATE POLICY nba_reconciliation_config_read ON public.nba_reconciliation_config FOR SELECT
    TO courtvision_app, courtvision_reconcile USING (true);
CREATE POLICY nba_reconciliation_queue_read ON public.nba_reconciliation_queue FOR SELECT
    TO courtvision_reconcile USING (true);
CREATE POLICY nba_reconciliation_days_read ON public.nba_reconciliation_days FOR SELECT
    TO courtvision_reconcile USING (true);
GRANT SELECT ON public.nba_reconciliation_config TO courtvision_app, courtvision_reconcile;
GRANT SELECT ON public.nba_prediction_backlog TO courtvision_app;
GRANT SELECT ON public.nba_reconciliation_queue, public.nba_reconciliation_days,
    public.nba_reconciliation_games, public.nba_prediction_backlog TO courtvision_reconcile;

REVOKE ALL ON FUNCTION public.enqueue_nba_game(), public.guard_canonical_prediction_result(),
    public.reconcile_nba_game(text, text, text, text, integer, integer),
    public.note_nba_reconciliation_day(date, integer), public.note_nba_reconciliation_game(text, text),
    public.settle_canonical_prediction(text, text)
    FROM PUBLIC, anon, authenticated, courtvision_ingest, courtvision_app, courtvision_reconcile;
GRANT EXECUTE ON FUNCTION public.reconcile_nba_game(text, text, text, text, integer, integer),
    public.note_nba_reconciliation_day(date, integer), public.note_nba_reconciliation_game(text, text),
    public.settle_canonical_prediction(text, text)
    TO courtvision_reconcile;

COMMIT;
