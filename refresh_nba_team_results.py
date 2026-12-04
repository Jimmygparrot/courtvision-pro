from nba_predictions import refresh_team_snapshot_with_fallback


if __name__ == "__main__":
    # Uses the NBA API first and ESPN if stats.nba.com times out or refuses.
    latest_game_date = refresh_team_snapshot_with_fallback()
    print(f"Current-season team results refreshed through {latest_game_date}.")
