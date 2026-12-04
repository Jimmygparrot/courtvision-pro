"""Fallbacks for when stats.nba.com times out or refuses a cloud host."""
from datetime import date

import pandas as pd
import pytest
from nba_api.stats.endpoints import leaguegamelog

import espn_results
import nba_predictions
from test_espn_results import board, event, fetcher, scheduled
from test_team_results_refresh import completed_team_games


def timeout(**kwargs):
    raise TimeoutError("NBA API timed out")


def setup_files(tmp_path):
    snapshot = tmp_path / "nba_games_2026-27.csv"
    completed_team_games("2026-11-18", 22600001).to_csv(snapshot, index=False)
    sched = scheduled(("0022600100", "2026-11-19", "ATL", "BOS"))
    sched["gameDateTimeUTC"] = "2026-11-20T00:00:00Z"
    schedule = tmp_path / "nba_schedule_2026-27.csv"
    sched.to_csv(schedule, index=False)
    return snapshot, schedule


@pytest.fixture
def api_down(monkeypatch):
    monkeypatch.setattr(leaguegamelog, "LeagueGameLog", timeout)
    monkeypatch.setattr(nba_predictions, "_today_eastern",
                        lambda: date(2026, 11, 20))


def test_espn_takes_over_when_the_nba_api_times_out(
    monkeypatch, tmp_path, api_down
):
    snapshot, schedule = setup_files(tmp_path)
    monkeypatch.setattr(
        espn_results, "fetch_scoreboard",
        fetcher({date(2026, 11, 19): board(event("ATL", "BOS", 101, 99))}))

    latest = nba_predictions.refresh_team_snapshot_with_fallback(
        snapshot, schedule)

    refreshed = pd.read_csv(snapshot, dtype={"GAME_ID": str})
    assert latest == date(2026, 11, 19)
    assert len(refreshed) == 32
    new = refreshed[refreshed["GAME_ID"] == "0022600100"]
    assert sorted(new["WL"]) == ["L", "W"]
    assert refreshed["TEAM_ID"].nunique() == 30
    kept = completed_team_games("2026-11-18", 22600001)
    assert len(refreshed[refreshed["GAME_DATE"] == "2026-11-18"]) == len(kept)
    assert not list(tmp_path.glob(".*.tmp"))


def test_the_original_error_is_raised_when_both_sources_fail(
    monkeypatch, tmp_path, api_down
):
    snapshot, schedule = setup_files(tmp_path)
    before = snapshot.read_bytes()
    monkeypatch.setattr(
        espn_results, "fetch_scoreboard",
        fetcher({date(2026, 11, 19): espn_results.EspnUnavailable("down")}))

    with pytest.raises(TimeoutError, match="timed out"):
        nba_predictions.refresh_team_snapshot_with_fallback(snapshot, schedule)

    assert snapshot.read_bytes() == before


def test_without_a_saved_schedule_the_api_error_is_still_raised(
    tmp_path, api_down
):
    snapshot, schedule = setup_files(tmp_path)
    schedule.unlink()
    before = snapshot.read_bytes()

    with pytest.raises(TimeoutError):
        nba_predictions.refresh_team_snapshot_with_fallback(snapshot, schedule)

    assert snapshot.read_bytes() == before


def test_a_working_nba_api_is_still_used_first(monkeypatch, tmp_path):
    snapshot, schedule = setup_files(tmp_path)
    games = pd.concat([completed_team_games("2026-11-18", 22600001),
                       completed_team_games("2026-11-19", 22600100)],
                      ignore_index=True)

    class LeagueGameLog:
        def __init__(self, **kwargs):
            pass

        def get_data_frames(self):
            return [games]

    monkeypatch.setattr(leaguegamelog, "LeagueGameLog", LeagueGameLog)
    monkeypatch.setattr(nba_predictions, "_today_eastern",
                        lambda: date(2026, 11, 20))
    monkeypatch.setattr(
        espn_results, "fetch_scoreboard",
        lambda day: (_ for _ in ()).throw(AssertionError("ESPN not needed")))

    latest = nba_predictions.refresh_team_snapshot_with_fallback(
        snapshot, schedule)

    assert latest == date(2026, 11, 19)


# --- the app's loader: a timeout is not retried on every refresh -----------

def write_stale_snapshot(root, game_date="2026-11-18"):
    path = (root / "data" / "historical"
            / f"nba_games_{nba_predictions.CURRENT_SEASON}.csv")
    path.parent.mkdir(parents=True)
    pd.DataFrame([
        {"TEAM_ID": 1, "GAME_DATE": game_date, "WL": "W"},
        {"TEAM_ID": 2, "GAME_DATE": game_date, "WL": "L"},
    ]).to_csv(path, index=False)


def test_the_loader_skips_the_nba_api_during_the_cooldown(
    monkeypatch, tmp_path
):
    write_stale_snapshot(tmp_path)
    monkeypatch.setattr(nba_predictions, "ROOT", tmp_path)
    monkeypatch.setattr(nba_predictions, "_today_eastern",
                        lambda: date(2026, 11, 21))
    calls = []

    def failing(**kwargs):
        calls.append(kwargs)
        raise TimeoutError("NBA API unavailable")

    monkeypatch.setattr(leaguegamelog, "LeagueGameLog", failing)

    first = nba_predictions.load_current_season_team_games()
    second = nba_predictions.load_current_season_team_games()

    assert len(calls) == 1
    assert "TimeoutError" in first.attrs["warning"]
    assert "recently timed out" in second.attrs["warning"]
    assert second.attrs["is_stale"] is True
    assert second["GAME_DATE"].tolist() == ["2026-11-18", "2026-11-18"]


def test_the_loader_retries_after_the_cooldown_and_recovers(
    monkeypatch, tmp_path
):
    write_stale_snapshot(tmp_path)
    monkeypatch.setattr(nba_predictions, "ROOT", tmp_path)
    monkeypatch.setattr(nba_predictions, "_today_eastern",
                        lambda: date(2026, 11, 21))
    clock = {"now": 1000.0}
    monkeypatch.setattr(nba_predictions.time, "monotonic", lambda: clock["now"])
    calls = []

    class Recovering:
        def __init__(self, **kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                raise TimeoutError("NBA API unavailable")

        def get_data_frames(self):
            return [pd.DataFrame([
                {"TEAM_ID": 1, "GAME_DATE": "2026-11-20", "WL": "W"},
                {"TEAM_ID": 2, "GAME_DATE": "2026-11-20", "WL": "L"}])]

    monkeypatch.setattr(leaguegamelog, "LeagueGameLog", Recovering)

    nba_predictions.load_current_season_team_games()
    clock["now"] += nba_predictions.NBA_API_COOLDOWN_SECONDS + 1
    recovered = nba_predictions.load_current_season_team_games()

    assert len(calls) == 2
    assert recovered.attrs["source"] == "NBA API"
    assert recovered.attrs["is_stale"] is False
    assert not nba_predictions._nba_api_cooling_down()


def test_tests_cannot_reach_the_real_network():
    import socket

    sock = socket.socket()
    try:
        with pytest.raises(ConnectionRefusedError):
            sock.connect(("203.0.113.7", 443))
    finally:
        sock.close()
