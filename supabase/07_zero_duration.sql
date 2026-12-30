-- Apply as owner after 06. One atomic change, retaining both original branches.
ALTER TABLE public.nba_player_game_lines
  DROP CONSTRAINT nba_player_game_lines_disposition_check,
  DROP CONSTRAINT nba_player_game_lines_check,
  ADD CONSTRAINT nba_player_game_lines_check CHECK (
    (disposition = 'played' AND seconds > 0
        AND stats ?& ARRAY['PTS','REB','AST']
        AND jsonb_typeof(stats->'PTS') = 'number' AND (stats->>'PTS') ~ '^[0-9]+$'
        AND jsonb_typeof(stats->'REB') = 'number' AND (stats->>'REB') ~ '^[0-9]+$'
        AND jsonb_typeof(stats->'AST') = 'number' AND (stats->>'AST') ~ '^[0-9]+$')
    OR (disposition = 'did_not_play' AND seconds = 0 AND stats = '{}'::jsonb)
    OR (disposition = 'zero_duration' AND seconds = 0 AND stats = '{}'::jsonb
        AND game_id = '0022600309' AND player_id = 201599 AND team_id = '1610612740'
        AND reason = 'NBA 20261129_NOPPOR_book p20 Q4 00:02.9 in/out')
  );
