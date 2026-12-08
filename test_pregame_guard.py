"""A game whose result is already known is never saved as a pregame prediction.

After the schedule mismatch, two games that had finished on Dec 2 were still
listed as "scheduled" on Dec 3 with a future tipoff, so the app could have
saved a prediction for a game that was already over.
"""
import sqlite3
from datetime import date

import pandas as pd

import nba_predictions as nba
from test_espn_results import patch_loader, write_loader_files
from test_espn_schedule_mismatch import dec2_boards, dec2_schedule
from test_refresh_results_and_history import _prediction


def saved_ids(db):
    with sqlite3.connect(db) as connection:
        return {row[0] for row in connection.execute(
            "SELECT game_id FROM predictions")}


def two_predictions():
    return pd.concat([_prediction("0022600001", "1610612738", "1610612752", "Home"),
                      _prediction("0022600002", "1610612744", "1610612763", "Away")],
                     ignore_index=True)


def test_games_with_a_known_result_are_not_saved(tmp_path):
    db = tmp_path / "h.sqlite3"

    saved = nba.save_prediction_snapshots(
        two_predictions(), db, exclude_game_ids={"0022600001"})

    assert saved == 1
    assert saved_ids(db) == {"0022600002"}


def test_exclusion_matches_ids_that_lost_their_leading_zeros(tmp_path):
    db = tmp_path / "h.sqlite3"

    nba.save_prediction_snapshots(
        two_predictions(), db, exclude_game_ids={22600001, "22600002"})

    assert not db.exists() or saved_ids(db) == set()


def test_without_exclusions_behaviour_is_unchanged(tmp_path):
    db = tmp_path / "h.sqlite3"

    assert nba.save_prediction_snapshots(two_predictions(), db) == 2
    assert nba.save_prediction_snapshots(two_predictions(), db) == 0  # no dupes
    assert saved_ids(db) == {"0022600001", "0022600002"}


def test_a_dict_of_results_can_be_passed_directly(tmp_path):
    db = tmp_path / "h.sqlite3"
    results = {"0022600002": "3"}  # what extract_completed_results returns

    nba.save_prediction_snapshots(two_predictions(), db, exclude_game_ids=results)

    assert saved_ids(db) == {"0022600001"}


def test_the_stale_schedule_case_is_blocked_end_to_end(
    monkeypatch, tmp_path
):
    write_loader_files(tmp_path, "2026-11-30", dec2_schedule())
    patch_loader(monkeypatch, tmp_path, date(2026, 12, 3), dec2_boards())
    results = nba.load_current_season_team_games()
    final = nba.extract_completed_results(results)
    assert "0022600336" in final  # IND @ ATL, played Dec 2

    stale = _prediction("0022600336", "1610612737", "1610612754", "Home")
    stale["game_date"] = "2026-12-03"            # what the stale schedule said
    stale["tipoff_utc"] = "2026-12-04T00:00:00+00:00"
    stale["created_at"] = "2026-12-03T15:00:00+00:00"
    upcoming = _prediction("0022600337", "1610612762", "1610612745", "Home")
    upcoming["game_date"] = "2026-12-03"
    upcoming["tipoff_utc"] = "2026-12-04T02:00:00+00:00"
    upcoming["created_at"] = "2026-12-03T15:00:00+00:00"
    db = tmp_path / "h.sqlite3"

    nba.save_prediction_snapshots(
        pd.concat([stale, upcoming], ignore_index=True), db,
        exclude_game_ids=final)

    assert saved_ids(db) == {"0022600337"}
