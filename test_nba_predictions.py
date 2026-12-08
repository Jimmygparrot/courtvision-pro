import math
import logging
from datetime import date, datetime, timezone

import pandas as pd
import pytest
from nba_api.stats.endpoints import leaguegamelog

from backtesting.nba_daily_predictions import build_prediction_pdf
import nba_predictions
from nba_predictions import (
    _local_schedule,
    _scoreboard_schedule,
    build_pregame_predictions,
    extract_completed_results,
    format_eastern_datetime,
    load_current_season_team_games,
    load_todays_matchups,
    prediction_accuracy,
    read_prediction_history,
    save_prediction_snapshots,
    team_strengths_for_date,
    update_prediction_results,
)


NOW = datetime(2026, 11, 18, 16, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("timestamp", "expected"),
    [
        (
            "2026-11-20T00:44:15.963797+00:00",
            "Nov 19, 2026, 7:44 PM EST",
        ),
        (
            "2026-07-20T00:44:15.963797+00:00",
            "Jul 19, 2026, 8:44 PM EDT",
        ),
        (
            "2026-11-20T00:00:00Z",
            "Nov 19, 2026, 7:00 PM EST",
        ),
    ],
)
def test_utc_timestamp_formats_as_eastern_wall_time(timestamp, expected):
    assert format_eastern_datetime(timestamp) == expected


def test_unparseable_timestamp_is_labeled_unavailable():
    assert format_eastern_datetime(None) == "Unavailable"
    assert format_eastern_datetime("not a timestamp") == "Unavailable"


def schedule_rows():
    return pd.DataFrame([
        {
            "game_id": "game-1",
            "game_date": "2026-11-18",
            "tipoff_utc": "2026-11-18T23:00:00Z",
            "home_team_id": "1610612738",
            "home_team": "Home",
            "away_team_id": "1610612752",
            "away_team": "Away",
            "status": "scheduled",
        },
        {
            "game_id": "game-started",
            "game_date": "2026-11-18",
            "tipoff_utc": "2026-11-18T15:00:00Z",
            "home_team_id": "1",
            "home_team": "Home",
            "away_team_id": "3",
            "away_team": "Started opponent",
            "status": "in_progress",
        },
        {
            "game_id": "stale-status-started",
            "game_date": "2026-11-18",
            "tipoff_utc": "2026-11-18T15:00:00Z",
            "home_team_id": "8",
            "home_team": "Stale-status home",
            "away_team_id": "9",
            "away_team": "Stale-status away",
            "status": "scheduled",
        },
        {
            "game_id": "game-final",
            "game_date": "2026-11-18",
            "tipoff_utc": "2026-11-18T14:00:00Z",
            "home_team_id": "4",
            "home_team": "Final home",
            "away_team_id": "5",
            "away_team": "Final away",
            "status": "final",
        },
        {
            "game_id": "unknown-tipoff",
            "game_date": "2026-11-18",
            "tipoff_utc": None,
            "home_team_id": "6",
            "home_team": "Unknown-time home",
            "away_team_id": "7",
            "away_team": "Unknown-time away",
            "status": "scheduled",
        },
    ])


def team_result_rows(game_date):
    return pd.DataFrame([
        {
            "TEAM_ID": 1,
            "GAME_DATE": game_date,
            "WL": "W",
        },
        {
            "TEAM_ID": 2,
            "GAME_DATE": game_date,
            "WL": "L",
        },
    ])


def write_team_snapshot(root, game_date):
    snapshot = (
        root
        / "data"
        / "historical"
        / f"nba_games_{nba_predictions.CURRENT_SEASON}.csv"
    )
    snapshot.parent.mkdir(parents=True)
    team_result_rows(game_date).to_csv(snapshot, index=False)
    return snapshot


def test_fresh_team_snapshot_is_used_without_api_request(
    monkeypatch, tmp_path
):
    write_team_snapshot(tmp_path, "2026-11-20")
    monkeypatch.setattr(nba_predictions, "ROOT", tmp_path)
    monkeypatch.setattr(
        nba_predictions,
        "_today_eastern",
        lambda: date(2026, 11, 21),
    )

    def unexpected(**kwargs):
        raise AssertionError("A fresh team snapshot should not call the API")

    monkeypatch.setattr(leaguegamelog, "LeagueGameLog", unexpected)

    results = load_current_season_team_games()

    assert results["GAME_DATE"].tolist() == [
        "2026-11-20",
        "2026-11-20",
    ]
    assert results.attrs["source"] == "saved current-season snapshot"
    assert results.attrs["latest_game_date"] == "2026-11-20"
    assert results.attrs["is_stale"] is False
    assert results.attrs["warning"] is None


def test_stale_team_snapshot_uses_successful_api_refresh(
    monkeypatch, tmp_path
):
    write_team_snapshot(tmp_path, "2026-11-18")
    monkeypatch.setattr(nba_predictions, "ROOT", tmp_path)
    monkeypatch.setattr(
        nba_predictions,
        "_today_eastern",
        lambda: date(2026, 11, 21),
    )
    api_results = team_result_rows("2026-11-20")
    calls = []

    class LeagueGameLog:
        def __init__(self, **kwargs):
            calls.append(kwargs)

        def get_data_frames(self):
            return [api_results]

    monkeypatch.setattr(leaguegamelog, "LeagueGameLog", LeagueGameLog)

    results = load_current_season_team_games()

    assert calls == [{
        "player_or_team_abbreviation": "T",
        "season": "2026-27",
        "season_type_all_star": "Regular Season",
        "timeout": nba_predictions.NBA_API_FALLBACK_TIMEOUT_SECONDS,
    }]
    assert results["GAME_DATE"].tolist() == [
        "2026-11-20",
        "2026-11-20",
    ]
    assert results.attrs["source"] == "NBA API"
    assert results.attrs["latest_game_date"] == "2026-11-20"
    assert results.attrs["is_stale"] is False
    assert results.attrs["warning"] is None


def test_stale_team_snapshot_is_used_and_warned_when_api_times_out(
    monkeypatch, tmp_path, caplog
):
    write_team_snapshot(tmp_path, "2026-11-18")
    monkeypatch.setattr(nba_predictions, "ROOT", tmp_path)
    monkeypatch.setattr(
        nba_predictions,
        "_today_eastern",
        lambda: date(2026, 11, 21),
    )

    def unavailable(**kwargs):
        raise TimeoutError("NBA API unavailable")

    monkeypatch.setattr(leaguegamelog, "LeagueGameLog", unavailable)

    with caplog.at_level(logging.WARNING, logger="nba_predictions"):
        results = load_current_season_team_games()
    _, sources = team_strengths_for_date(
        results,
        pd.DataFrame(),
        "2026-11-21",
    )

    assert results["GAME_DATE"].tolist() == [
        "2026-11-18",
        "2026-11-18",
    ]
    assert results.attrs["is_stale"] is True
    assert "TimeoutError" in results.attrs["warning"]
    assert "Nov 18, 2026" in results.attrs["warning"]
    assert sources["1"] == (
        "outdated current-season snapshot through Nov 18, 2026"
    )
    assert "using current-season team snapshot through Nov 18, 2026" in (
        caplog.text
    )


def test_rejected_snapshot_and_api_timeout_are_logged(
    monkeypatch, tmp_path, caplog
):
    snapshot = (
        tmp_path
        / "data"
        / "historical"
        / f"nba_games_{nba_predictions.CURRENT_SEASON}.csv"
    )
    snapshot.parent.mkdir(parents=True)
    pd.DataFrame([{
        "TEAM_ID": 1,
        "GAME_DATE": "2026-11-18",
        "WL": "N/A",
    }]).to_csv(snapshot, index=False)
    monkeypatch.setattr(nba_predictions, "ROOT", tmp_path)
    monkeypatch.setattr(
        nba_predictions,
        "_today_eastern",
        lambda: date(2026, 11, 21),
    )

    def unavailable(**kwargs):
        raise TimeoutError("NBA API unavailable")

    monkeypatch.setattr(leaguegamelog, "LeagueGameLog", unavailable)

    with caplog.at_level(logging.WARNING, logger="nba_predictions"):
        with pytest.raises(
            RuntimeError,
            match="no valid saved snapshot exists",
        ):
            load_current_season_team_games()

    assert str(snapshot) in caplog.text
    assert "no valid completed games" in caplog.text
    assert "no valid current-season snapshot is available" in caplog.text


def test_pregame_model_uses_only_prior_date_records():
    current = pd.DataFrame([
        {"TEAM_ID": 1610612738, "GAME_DATE": "NOV 17, 2026", "WL": "W"},
        {"TEAM_ID": 1610612738, "GAME_DATE": "NOV 18, 2026", "WL": "L"},
        {"TEAM_ID": 1610612752, "GAME_DATE": "NOV 17, 2026", "WL": "L"},
        {"TEAM_ID": 1610612752, "GAME_DATE": "NOV 18, 2026", "WL": "W"},
    ])
    previous = pd.DataFrame([
        {"TEAM_ID": 1610612738, "GAME_DATE": "APR 10, 2026", "WL": "L"},
        {"TEAM_ID": 1610612752, "GAME_DATE": "APR 10, 2026", "WL": "W"},
    ])

    predictions = build_pregame_predictions(
        schedule_rows(),
        current,
        previous,
        now=NOW,
    )

    assert predictions["game_id"].tolist() == ["game-1"]
    # November 18 outcomes are excluded: the ratings are 6/11 and 5/11.
    expected_probability = 1 / (
        1 + math.exp(
            -(0.1982 + 4.1196 * (1 / 11))
        )
    )
    assert predictions.iloc[0]["home_win_probability"] == pytest.approx(
        expected_probability
    )
    assert predictions.iloc[0]["rating_source"] == (
        "current-season results through prior day"
    )


def test_history_is_immutable_and_results_only_update_outcomes(tmp_path):
    history_path = tmp_path / "predictions.sqlite3"
    prediction = build_pregame_predictions(
        schedule_rows(),
        pd.DataFrame(),
        pd.DataFrame(),
        now=NOW,
    )
    assert save_prediction_snapshots(prediction, history_path) == 1

    changed_prediction = prediction.copy()
    changed_prediction.loc[0, "predicted_winner"] = "Away"
    changed_prediction.loc[0, "created_at"] = (
        datetime(2026, 11, 18, 16, 1, tzinfo=timezone.utc).isoformat()
    )
    assert save_prediction_snapshots(changed_prediction, history_path) == 0

    completed = pd.DataFrame([
        {
            "GAME_ID": "game-1",
            "TEAM_ID": "1610612738",
            "WL": "L",
            "MATCHUP": "Home vs. Away",
        },
        {
            "GAME_ID": "game-1",
            "TEAM_ID": "1610612752",
            "WL": "W",
            "MATCHUP": "Away @ Home",
        },
        {
            "GAME_ID": "incomplete",
            "TEAM_ID": "3",
            "WL": "W",
            "MATCHUP": "One vs. Two",
        },
    ])
    actuals = extract_completed_results(completed)
    assert actuals == {"game-1": "1610612752"}
    assert update_prediction_results(actuals, history_path) == 1

    history = read_prediction_history(history_path)
    assert history.iloc[0]["predicted_winner"] == prediction.iloc[0][
        "predicted_winner"
    ]
    assert history.iloc[0]["created_at"] == prediction.iloc[0]["created_at"]
    assert history.iloc[0]["actual_winner"] == "1610612752"
    assert prediction_accuracy(history) == (1, 0.0)


def test_started_or_completed_games_are_not_saved(tmp_path):
    predictions = build_pregame_predictions(
        schedule_rows(),
        pd.DataFrame(),
        pd.DataFrame(),
        now=NOW,
    )
    assert predictions["game_id"].tolist() == ["game-1"]
    assert save_prediction_snapshots(
        predictions,
        tmp_path / "predictions.sqlite3",
    ) == 1


def test_seven_placeholder_games_are_tbd_and_cannot_be_predicted(tmp_path):
    path = tmp_path / "schedule.csv"
    date = "2026-12-04"
    path.write_text(
        "gameId,gameDateTimeUTC,gameStatus,homeTeam_teamId,homeTeam_teamCity,"
        "homeTeam_teamName,awayTeam_teamId,awayTeam_teamCity,awayTeam_teamName\n"
        + "".join(f"00226012{i:02d},{date}T05:00:00Z,1,0,,,0,,\n" for i in range(1, 8)),
        encoding="utf-8",
    )
    placeholders = _local_schedule(path, date)
    assert len(placeholders) == 7
    assert placeholders["home_team"].eq("TBD").all()
    assert placeholders["away_team"].eq("TBD").all()
    assert build_pregame_predictions(
        placeholders, pd.DataFrame(), pd.DataFrame(),
        now=datetime(2026, 12, 1, tzinfo=timezone.utc),
    ).empty


@pytest.mark.parametrize(("field", "value"), [
    ("home_team_id", "0"), ("away_team_id", "9999999999"),
    ("home_team_id", None), ("away_team_id", "1610612738"),
    ("home_team", None), ("away_team", "NaN NaN"),
    ("home_team", ""), ("away_team", "TBD"),
])
def test_invalid_matchup_is_neither_predicted_nor_persisted(field, value, tmp_path):
    game = schedule_rows().iloc[[0]]
    prediction = build_pregame_predictions(game, pd.DataFrame(), pd.DataFrame(), now=NOW)
    invalid_game = game.copy()
    invalid_game.loc[invalid_game.index[0], field] = value
    assert build_pregame_predictions(
        invalid_game, pd.DataFrame(), pd.DataFrame(), now=NOW
    ).empty
    prediction.loc[prediction.index[0], field] = value
    path = tmp_path / "history.sqlite3"
    assert save_prediction_snapshots(prediction, path) == 0
    assert not path.exists()


@pytest.mark.parametrize("winner", ["NaN NaN", None, pd.NA])
def test_invalid_winner_does_not_block_valid_prediction(winner, tmp_path):
    prediction = build_pregame_predictions(
        schedule_rows().iloc[[0]], pd.DataFrame(), pd.DataFrame(), now=NOW
    )
    invalid = prediction.copy()
    invalid["game_id"] = "invalid"
    invalid["predicted_winner"] = winner
    path = tmp_path / "history.sqlite3"
    assert save_prediction_snapshots(pd.concat([invalid, prediction]), path) == 1
    assert read_prediction_history(path)["game_id"].tolist() == ["game-1"]


def test_postgres_save_filters_invalid_and_preserves_known_final_guard(monkeypatch):
    import db

    calls = []

    class Connection:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def transaction(self):
            return self

        def execute(self, sql, params=()):
            if "to_regclass" in sql:
                return type("Result", (), {"fetchone": lambda self: {"allowed": True}})()
            calls.append(params)
            return type("Result", (), {"rowcount": 1})()

    monkeypatch.setattr(db, "connect", lambda: Connection())
    valid = build_pregame_predictions(
        schedule_rows().iloc[[0]], pd.DataFrame(), pd.DataFrame(), now=NOW
    )
    invalid = valid.copy()
    invalid["game_id"] = "invalid"
    invalid["home_team_id"] = "0"
    final = valid.copy()
    final["game_id"] = "22600002"
    assert save_prediction_snapshots(
        pd.concat([valid, invalid, final]), exclude_game_ids={"0022600002"}
    ) == 1
    assert [row[0] for row in calls] == ["game-1"]

    bad_params = list(calls[0])
    bad_params[4] = "NaN NaN"
    assert db.save_predictions([tuple(bad_params)]) == 0
    assert len(calls) == 1


def test_scoreboard_unassigned_teams_are_tbd_without_predictions(monkeypatch, tmp_path):
    class FakeScoreboard:
        def __init__(self, **kwargs):
            self.game_header = self

        def get_data_frame(self):
            return pd.DataFrame([{
                "gameId": "0022601201", "gameCode": "20261204/TBDTBD",
                "gameStatus": 1, "gameTimeUTC": "2026-12-05T00:00:00Z",
            }])

    monkeypatch.setattr("nba_api.stats.endpoints.scoreboardv3.ScoreboardV3", FakeScoreboard)
    games = _scoreboard_schedule("2026-12-04", tmp_path / "missing.csv")
    assert games.iloc[0]["home_team"] == "TBD"
    assert games.iloc[0]["away_team"] == "TBD"
    assert build_pregame_predictions(
        games, pd.DataFrame(), pd.DataFrame(), now=NOW
    ).empty


def _saved_schedule(path, utc_times):
    pd.DataFrame([{
        "gameId": f"fixture-{index}",
        "gameDateTimeUTC": tipoff,
        "gameStatus": 1,
        "homeTeam_teamId": 1610612738,
        "homeTeam_teamCity": "Boston",
        "homeTeam_teamName": "Celtics",
        "awayTeam_teamId": 1610612752,
        "awayTeam_teamCity": "New York",
        "awayTeam_teamName": "Knicks",
    } for index, tipoff in enumerate(utc_times)]).to_csv(path, index=False)


def _scoreboard_spy(monkeypatch, result=None, error=None):
    calls = []

    def scoreboard(*args, **kwargs):
        calls.append(args)
        if error:
            raise error
        return result if result is not None else pd.DataFrame()

    monkeypatch.setattr("nba_predictions._scoreboard_schedule", scoreboard)
    return calls


def test_saved_schedule_date_with_games_skips_scoreboard(monkeypatch, tmp_path):
    path = tmp_path / "schedule.csv"
    _saved_schedule(path, ["2026-11-18T23:00:00Z", "2026-11-20T23:00:00Z"])
    calls = _scoreboard_spy(monkeypatch, error=TimeoutError("down"))

    games, source, warning = load_todays_matchups("2026-11-20", path)

    assert games["game_id"].tolist() == ["fixture-1"]
    assert (source, warning) == ("saved schedule", None)
    assert calls == []


def test_missing_date_inside_saved_schedule_requires_scoreboard(
    monkeypatch, tmp_path
):
    path = tmp_path / "schedule.csv"
    _saved_schedule(path, ["2026-11-25T23:00:00Z", "2026-11-28T00:00:00Z"])
    calls = _scoreboard_spy(monkeypatch)

    # 2026-11-28T00:00Z is 7 PM ET on the 27th, so the 26th has no games.
    games, source, warning = load_todays_matchups("2026-11-26", path)

    assert games.empty
    assert (source, warning) == ("NBA scoreboard", None)
    assert len(calls) == 1


@pytest.mark.parametrize("game_date", ["2026-11-17", "2026-11-28"])
def test_date_outside_saved_schedule_still_uses_scoreboard(
    monkeypatch, tmp_path, game_date
):
    path = tmp_path / "schedule.csv"
    _saved_schedule(path, ["2026-11-18T23:00:00Z", "2026-11-20T23:00:00Z"])
    live = pd.DataFrame([{"game_id": "live-1", "game_date": game_date}])
    calls = _scoreboard_spy(monkeypatch, result=live)

    games, source, warning = load_todays_matchups(game_date, path)

    assert len(calls) == 1
    assert games["game_id"].tolist() == ["live-1"]
    assert (source, warning) == ("NBA scoreboard", None)


def test_date_outside_saved_schedule_reports_scoreboard_timeout(
    monkeypatch, tmp_path
):
    path = tmp_path / "schedule.csv"
    _saved_schedule(path, ["2026-11-18T23:00:00Z"])
    _scoreboard_spy(monkeypatch, error=TimeoutError("down"))

    games, source, warning = load_todays_matchups("2027-06-01", path)

    assert games.empty
    assert source == "unavailable"
    assert "TimeoutError" in warning


def test_missing_saved_schedule_still_uses_scoreboard(monkeypatch, tmp_path):
    calls = _scoreboard_spy(monkeypatch)

    load_todays_matchups("2026-11-26", tmp_path / "missing.csv")

    assert len(calls) == 1


def _live_game(game_id="22601234", status=1, tipoff="2026-12-07T00:30:00Z"):
    return {
        "gameId": game_id, "gameTimeUTC": tipoff, "gameStatus": status,
        "homeTeam": {"teamId": 1610612738, "score": 99},
        "awayTeam": {"teamId": 1610612752, "score": 98},
    }


def test_today_live_scoreboard_finds_games_missing_inside_saved_span(monkeypatch, tmp_path):
    import todays_schedule

    path = tmp_path / "schedule.csv"
    _saved_schedule(path, ["2026-12-05T00:00:00Z", "2026-12-09T00:00:00Z"])
    monkeypatch.setattr(nba_predictions, "_today_eastern", lambda: date(2026, 12, 6))
    monkeypatch.setattr(
        todays_schedule, "cached_live_scoreboard",
        lambda key: {"games": {"0022601234": _live_game()}},
    )
    games, source, warning = load_todays_matchups("2026-12-06", path)
    game = games.iloc[0]
    assert (source, warning) == ("NBA scoreboard", None)
    assert (game["game_id"], game["game_date"]) == ("0022601234", "2026-12-06")
    assert game["tipoff_utc"] == pd.Timestamp("2026-12-07T00:30:00Z")
    assert (game["home_team_id"], game["home_team"]) == ("1610612738", "Boston Celtics")
    assert (game["away_team_id"], game["away_team"]) == ("1610612752", "New York Knicks")
    assert game["status"] == "scheduled"
    assert len(build_pregame_predictions(
        games, pd.DataFrame(), pd.DataFrame(),
        now=datetime(2026, 12, 6, 18, tzinfo=timezone.utc),
    )) == 1


def test_today_live_board_includes_all_seven_when_saved_date_is_incomplete(monkeypatch, tmp_path):
    import nba_api.live.nba.endpoints.scoreboard as scoreboard
    import todays_schedule

    path = tmp_path / "schedule.csv"
    _saved_schedule(path, ["2026-12-07T00:30:00Z"])
    monkeypatch.setattr(nba_predictions, "_today_eastern", lambda: date(2026, 12, 6))
    payload = [_live_game(str(22601230 + index)) for index in range(7)]

    class Fake:
        def __init__(self, timeout):
            assert timeout == 10

        def get_dict(self):
            return {"scoreboard": {"gameDate": "2026-12-06", "games": payload}}

    monkeypatch.setattr(scoreboard, "ScoreBoard", Fake)
    todays_schedule.cached_live_scoreboard.clear()
    try:
        games, source, warning = load_todays_matchups("2026-12-06", path)
    finally:
        todays_schedule.cached_live_scoreboard.clear()
    assert len(games) == 7
    assert games["game_id"].tolist() == [str(22601230 + i).zfill(10) for i in range(7)]
    assert (source, warning) == ("NBA scoreboard", None)


@pytest.mark.parametrize("status", [2, 3, None])
def test_live_started_or_unknown_game_never_predicted(monkeypatch, tmp_path, status):
    import todays_schedule

    monkeypatch.setattr(nba_predictions, "_today_eastern", lambda: date(2026, 12, 6))
    monkeypatch.setattr(
        todays_schedule, "cached_live_scoreboard",
        lambda key: {"games": {"0022601234": _live_game(status=status)}},
    )
    games, _, _ = load_todays_matchups("2026-12-06", tmp_path / "missing.csv")
    assert build_pregame_predictions(
        games, pd.DataFrame(), pd.DataFrame(),
        now=datetime(2026, 12, 6, 18, tzinfo=timezone.utc),
    ).empty


def test_today_provider_failure_falls_back_without_predicting(monkeypatch, tmp_path):
    import todays_schedule

    path = tmp_path / "schedule.csv"
    _saved_schedule(path, ["2026-12-07T00:30:00Z"])
    monkeypatch.setattr(nba_predictions, "_today_eastern", lambda: date(2026, 12, 6))

    def unavailable(key):
        raise TimeoutError("down")

    monkeypatch.setattr(todays_schedule, "cached_live_scoreboard", unavailable)
    games, source, warning = load_todays_matchups("2026-12-06", path)
    assert source == "saved schedule" and "withheld" in warning
    assert games.iloc[0]["status"] == "unknown"
    assert build_pregame_predictions(
        games, pd.DataFrame(), pd.DataFrame(),
        now=datetime(2026, 12, 6, 18, tzinfo=timezone.utc),
    ).empty
    games, source, warning = load_todays_matchups("2026-12-06", tmp_path / "missing.csv")
    assert games.empty and source == "unavailable" and "TimeoutError" in warning


def test_today_empty_scoreboard_confirms_off_day_or_warns_on_conflict(monkeypatch, tmp_path):
    import todays_schedule

    path = tmp_path / "schedule.csv"
    _saved_schedule(path, ["2026-12-05T00:00:00Z", "2026-12-09T00:00:00Z"])
    monkeypatch.setattr(nba_predictions, "_today_eastern", lambda: date(2026, 12, 6))
    monkeypatch.setattr(todays_schedule, "cached_live_scoreboard", lambda key: {"games": {}})
    games, source, warning = load_todays_matchups("2026-12-06", path)
    assert games.empty and (source, warning) == ("NBA scoreboard", None)
    _saved_schedule(path, ["2026-12-07T00:30:00Z"])
    games, source, warning = load_todays_matchups("2026-12-06", path)
    assert source == "saved schedule" and "withheld" in warning
    assert games.iloc[0]["status"] == "unknown"


def test_known_completed_result_is_never_reconstructed_as_prediction():
    game = schedule_rows().iloc[[0]].copy()
    results = pd.DataFrame([
        {"GAME_ID": "game-1", "TEAM_ID": "1610612738", "WL": "W", "MATCHUP": "BOS vs. NYK"},
        {"GAME_ID": "game-1", "TEAM_ID": "1610612752", "WL": "L", "MATCHUP": "NYK @ BOS"},
    ])
    assert build_pregame_predictions(game, results, pd.DataFrame(), now=NOW).empty


def test_pdf_report_is_generated_in_memory_for_letter_page():
    predictions = build_pregame_predictions(
        schedule_rows().iloc[[0]],
        pd.DataFrame(),
        pd.DataFrame(),
        now=NOW,
    )
    report = build_prediction_pdf(predictions, "2026-11-18")

    assert report.startswith(b"%PDF-")
    assert len(report) > 500


def test_saved_schedule_takes_priority_without_calling_the_scoreboard(
    monkeypatch, tmp_path
):
    schedule_path = tmp_path / "schedule.csv"
    pd.DataFrame([{
        "gameId": "fixture",
        "gameDateTimeUTC": "2026-11-18T23:00:00Z",
        "gameStatus": 1,
        "homeTeam_teamId": 1610612738,
        "homeTeam_teamCity": "Boston",
        "homeTeam_teamName": "Celtics",
        "awayTeam_teamId": 1610612752,
        "awayTeam_teamCity": "New York",
        "awayTeam_teamName": "Knicks",
    }]).to_csv(schedule_path, index=False)
    scoreboard_calls = []

    def unavailable(*args, **kwargs):
        scoreboard_calls.append(args)
        raise TimeoutError("service unavailable")

    monkeypatch.setattr("nba_predictions._scoreboard_schedule", unavailable)
    games, source, warning = load_todays_matchups(
        "2026-11-18",
        schedule_path,
    )

    assert source == "saved schedule"
    assert warning is None
    assert scoreboard_calls == []
    assert games.iloc[0]["game_id"] == "fixture"
    assert games.iloc[0]["home_team"] == "Boston Celtics"


def test_missing_saved_schedule_and_scoreboard_timeout_is_unavailable(
    monkeypatch, tmp_path
):
    def unavailable(*args, **kwargs):
        raise TimeoutError("service unavailable")

    monkeypatch.setattr("nba_predictions._scoreboard_schedule", unavailable)
    games, source, warning = load_todays_matchups(
        "2026-11-18",
        tmp_path / "missing_schedule.csv",
    )

    assert games.empty
    assert source == "unavailable"
    assert "TimeoutError" in warning


def test_scoreboard_v3_utc_tipoff_joins_schedule_with_unpadded_game_id(
    monkeypatch, tmp_path
):
    schedule_path = tmp_path / "schedule.csv"
    pd.DataFrame([{
        "gameId": "22600270",
        "gameDateTimeUTC": "2026-11-20T01:00:00Z",
        "gameStatus": 1,
        "homeTeam_teamId": 1610612763,
        "homeTeam_teamCity": "Memphis",
        "homeTeam_teamName": "Grizzlies",
        "awayTeam_teamId": 1610612744,
        "awayTeam_teamCity": "Golden State",
        "awayTeam_teamName": "Warriors",
    }]).to_csv(schedule_path, index=False)

    headers = pd.DataFrame([{
        "gameId": "0022600270",
        "gameCode": "20261119/GSWMEM",
        "gameStatus": 1,
        "gameTimeUTC": "2026-11-20T01:00:00Z",
        "gameEt": "2026-11-19T20:00:00Z",
    }])

    class FakeScoreboard:
        def __init__(self, **kwargs):
            assert kwargs == {"game_date": "2026-11-19", "timeout": 30}
            self.game_header = self

        def get_data_frame(self):
            return headers

    monkeypatch.setattr(
        "nba_api.stats.endpoints.scoreboardv3.ScoreboardV3",
        FakeScoreboard,
    )

    games = _scoreboard_schedule("2026-11-19", schedule_path)

    local_games = _local_schedule(schedule_path, "2026-11-19")
    assert local_games["game_id"].tolist() == ["0022600270"]
    assert _local_schedule(schedule_path, "2026-11-20").empty
    assert len(games) == 1
    assert games.iloc[0]["game_id"] == "0022600270"
    assert games.iloc[0]["game_date"] == "2026-11-19"
    assert games.iloc[0]["tipoff_utc"] == pd.Timestamp(
        "2026-11-20T01:00:00Z"
    )
    assert games.iloc[0]["home_team"] == "Memphis Grizzlies"
    assert games.iloc[0]["away_team"] == "Golden State Warriors"
    assert games.iloc[0]["status"] == "scheduled"


def test_scoreboard_final_game_is_never_returned_as_pregame_prediction(
    monkeypatch, tmp_path
):
    schedule_path = tmp_path / "schedule.csv"
    pd.DataFrame([{
        "gameId": "22600270",
        "gameDateTimeUTC": "2026-11-20T01:00:00Z",
        "gameStatus": 1,
        "homeTeam_teamId": 1610612763,
        "homeTeam_teamCity": "Memphis",
        "homeTeam_teamName": "Grizzlies",
        "awayTeam_teamId": 1610612744,
        "awayTeam_teamCity": "Golden State",
        "awayTeam_teamName": "Warriors",
    }]).to_csv(schedule_path, index=False)
    headers = pd.DataFrame([{
        "gameId": "0022600270",
        "gameCode": "20261119/GSWMEM",
        "gameStatus": 3,
        "gameTimeUTC": "2026-11-20T01:00:00Z",
    }])

    class FakeScoreboard:
        def __init__(self, **kwargs):
            self.game_header = self

        def get_data_frame(self):
            return headers

    monkeypatch.setattr(
        "nba_api.stats.endpoints.scoreboardv3.ScoreboardV3",
        FakeScoreboard,
    )
    games = _scoreboard_schedule("2026-11-19", schedule_path)
    predictions = build_pregame_predictions(
        games,
        pd.DataFrame(),
        pd.DataFrame(),
        now=datetime(2026, 11, 19, 19, 0, tzinfo=timezone.utc),
    )

    assert games.iloc[0]["status"] == "final"
    assert predictions.empty
