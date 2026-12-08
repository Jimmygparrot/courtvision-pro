BEGIN;

CREATE TABLE public.nba_games (
    game_id text PRIMARY KEY CHECK (game_id ~ '^00[1-6][0-9]{7}$'),
    tipoff_utc timestamptz,
    status text NOT NULL CHECK (
        status IN ('scheduled', 'live', 'final', 'postponed', 'canceled', 'unknown')
    ),
    home_team_id text CHECK (home_team_id ~ '^16106127(3[7-9]|[4-5][0-9]|6[0-6])$'),
    away_team_id text CHECK (away_team_id ~ '^16106127(3[7-9]|[4-5][0-9]|6[0-6])$'),
    nba_source text NOT NULL CHECK (nba_source IN ('nba_schedule', 'nba_live', 'nba_games_page')),
    espn_event_id text UNIQUE CHECK (espn_event_id ~ '^[0-9]+$'),
    home_score integer CHECK (home_score >= 0),
    away_score integer CHECK (away_score >= 0),
    CHECK (home_team_id <> away_team_id),
    CHECK (status NOT IN ('scheduled', 'live', 'final') OR
           (tipoff_utc IS NOT NULL AND home_team_id IS NOT NULL AND away_team_id IS NOT NULL)),
    CHECK (espn_event_id IS NULL OR
           (tipoff_utc IS NOT NULL AND home_team_id IS NOT NULL AND away_team_id IS NOT NULL)),
    CHECK (home_score IS NULL AND away_score IS NULL OR status = 'final')
);
CREATE INDEX nba_games_tipoff_idx ON public.nba_games (tipoff_utc);
ALTER TABLE public.nba_games ENABLE ROW LEVEL SECURITY;
REVOKE ALL ON public.nba_games FROM PUBLIC, anon, authenticated, courtvision_app;
GRANT SELECT ON public.nba_games TO courtvision_app;
CREATE POLICY nba_games_app_select ON public.nba_games FOR SELECT TO courtvision_app USING (true);

COMMIT;
