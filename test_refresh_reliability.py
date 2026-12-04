"""The statistics refresh on the December 2 scenario, end to end (mocked)."""
import json
from datetime import date, datetime, timezone

import pandas as pd
import pytest

import nba_predictions as nba
from scripts import refresh_statistics as rs
from test_espn_results import board, event, fetcher
from test_espn_schedule_mismatch import DEC2_GAMES, dec2_boards, dec2_schedule
from test_refresh_statistics import player_report, player_runner, snapshot_csv

TODAY = date(2026, 12, 3)
NOW = datetime(2026, 12, 3, 17, 0, tzinfo=timezone.utc)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setattr(nba, "_today_eastern", lambda: TODAY)
    (tmp_path / "data" / "historical").mkdir(parents=True)
    (tmp_path / rs.TEAM_CSV).write_text(snapshot_csv("2026-11-30"), encoding="utf-8")
    dec2_schedule().to_csv(tmp_path / rs.SCHEDULE_CSV, index=False)
    return tmp_path


def refresh(repo, boards=None, apply=True, report=None):
    return rs.run(
        repo, apply, out_dir=repo / "out", today=TODAY, now=NOW,
        fetch=fetcher(dec2_boards() if boards is None else boards),
        player_runner=player_runner(report or player_report(latest="2026-12-02")),
        env={})


def saved_games(repo):
    frame = pd.read_csv(repo / rs.TEAM_CSV, dtype=str)
    return frame, set(frame["GAME_ID"])


def test_the_december_2_games_are_saved_including_the_two_moved_ones(repo):
    code, outcome = refresh(repo)

    frame, ids = saved_games(repo)
    assert {g[0] for g in DEC2_GAMES[:11]} <= ids
    assert not frame.duplicated(["GAME_ID", "TEAM_ID"]).any()
    assert outcome["team_results"]["new_rows"] == 22
    assert outcome["team_results"]["complete_through"] == "2026-12-02"
    moved = frame[frame["GAME_ID"].isin(["0022600336", "0022600339"])]
    assert (moved["GAME_DATE"] == "2026-12-02").all()


def test_a_dry_run_reports_the_same_findings_without_writing(repo):
    before_team = (repo / rs.TEAM_CSV).read_bytes()
    before_schedule = (repo / rs.SCHEDULE_CSV).read_bytes()

    code, outcome = refresh(repo, apply=False)

    assert outcome["mode"] == "dry-run"
    assert outcome["team_results"]["new_rows"] == 22
    assert len(outcome["schedule"]["changes"]) == 2
    assert (repo / rs.TEAM_CSV).read_bytes() == before_team
    assert (repo / rs.SCHEDULE_CSV).read_bytes() == before_schedule
    assert not (repo / rs.STATUS_JSON).exists()


def test_the_saved_schedule_is_corrected_so_dates_match_what_was_played(repo):
    code, outcome = refresh(repo)

    schedule = nba._read_saved_schedule(repo / rs.SCHEDULE_CSV)
    dates = schedule.set_index("gameId")["game_date"]
    assert dates["0022600336"] == "2026-12-02"
    assert dates["0022600339"] == "2026-12-02"
    assert dates["0022600337"] == "2026-12-03"  # untouched
    assert len(schedule) == len(DEC2_GAMES)
    status = rs.read_status(repo)
    assert status["schedule"]["games_corrected"] == ["0022600336", "0022600339"]


def test_a_second_run_changes_nothing(repo):
    refresh(repo)
    snapshot = {p: p.read_bytes() for p in
                (repo / rs.TEAM_CSV, repo / rs.SCHEDULE_CSV, repo / rs.STATUS_JSON)}

    code, outcome = refresh(repo, report=player_report(latest="2026-12-02",
                                                      eligible=0, applied=False))

    assert outcome["status_file_changed"] is False
    assert outcome["team_results"]["new_rows"] == 0
    assert outcome["schedule"]["status"] == "up_to_date"
    for path, content in snapshot.items():
        assert path.read_bytes() == content


def test_status_records_what_the_dashboard_needs(repo):
    refresh(repo)

    status = rs.read_status(repo)
    assert status["team_results"]["latest_game_date"] == "2026-12-02"
    assert status["team_results"]["complete_through"] == "2026-12-02"
    assert status["player_stats"]["source_latest_game_date"] == "2026-12-02"
    assert status["last_successful_update"]["utc"] == "2026-12-03T17:00:00Z"
    assert status["last_successful_update"]["team_rows_added"] == 22
    assert status["last_errors"] == []


def test_a_game_that_finishes_after_an_earlier_run_is_picked_up_later(repo):
    in_progress = dec2_boards()
    finals = in_progress[date(2026, 12, 2)]["events"]
    live_game = event("BOS", "CHA", 60, 58, status="STATUS_IN_PROGRESS")
    in_progress[date(2026, 12, 2)] = board(live_game, *finals[1:])

    first_code, first = refresh(repo, boards=in_progress)

    _, ids = saved_games(repo)
    assert "0022600329" not in ids and "0022600330" in ids
    assert first["team_results"]["complete_through"] == "2026-12-01"

    code, second = refresh(repo)  # the game is final now

    frame, ids = saved_games(repo)
    assert "0022600329" in ids
    assert second["team_results"]["new_rows"] == 2
    assert second["team_results"]["complete_through"] == "2026-12-02"
    assert not frame.duplicated(["GAME_ID", "TEAM_ID"]).any()


def test_original_snapshot_rows_are_kept_byte_for_byte(repo):
    before = (repo / rs.TEAM_CSV).read_text(encoding="utf-8")
    header, _, body = before.partition("\n")

    refresh(repo)

    after = (repo / rs.TEAM_CSV).read_text(encoding="utf-8")
    assert after.startswith(header + "\n") and after.endswith(body)


def test_an_espn_outage_leaves_every_file_untouched_and_is_recorded(repo):
    from espn_results import EspnUnavailable

    down = {d: EspnUnavailable("Timeout") for d in (
        date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3))}
    before = {p: p.read_bytes() for p in (repo / rs.TEAM_CSV, repo / rs.SCHEDULE_CSV)}

    code, outcome = refresh(repo, boards=down)

    assert code == rs.EXIT_ERROR
    for path, content in before.items():
        assert path.read_bytes() == content
    errors = rs.read_status(repo)["last_errors"]
    assert {e["component"] for e in errors} >= {"team_results"}
    assert all("password" not in json.dumps(e).lower() for e in errors)
