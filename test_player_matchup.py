from datetime import date

import pandas as pd
import pytest

import db
import nba_predictions as nba
import todays_schedule as ts


CURRY = {"team_abbreviation": "GSW", "team_name": "Golden State Warriors"}
DAY = date(2026, 12, 10)
NOW = pd.Timestamp("2026-12-11T00:15:00Z")
TIPOFF = "2026-12-11T02:00:00Z"
GAME_ID = "0022600370"
WARRIORS = "1610612744"
NUGGETS = "1610612743"


@pytest.fixture
def legacy_schedule(monkeypatch):
    monkeypatch.setenv("COURTVISION_COORDINATED_WORKERS", "false")
    monkeypatch.setattr(nba, "_today_eastern", lambda: DAY)

    def local_schedule(path, day):
        assert day == DAY
        return pd.DataFrame()

    monkeypatch.setattr(nba, "_local_schedule", local_schedule)


def mock_board(monkeypatch, status=1, text="9:00 pm ET", tipoff=TIPOFF):
    def board(key):
        assert key == DAY.isoformat()
        return {"games": {GAME_ID: {
            "gameStatus": status,
            "gameStatusText": text,
            "gameTimeUTC": tipoff,
            "homeTeam": {"teamId": NUGGETS},
            "awayTeam": {"teamId": WARRIORS},
        }}}

    monkeypatch.setattr(ts, "cached_live_scoreboard", board)


def test_live_game_missing_from_csv_and_utc_rollover(monkeypatch, legacy_schedule):
    mock_board(monkeypatch)
    assert ts.find_player_matchup(CURRY, NOW) == ({
        "opponent": "Denver Nuggets",
        "date": "December 10, 2026 at 09:00 PM ET",
        "location": "Away",
    }, False)


@pytest.mark.parametrize(("status", "text", "tipoff"), [
    (2, "Q1", TIPOFF),
    (3, "Final", TIPOFF),
    (1, "Postponed", TIPOFF),
    (1, "Canceled", TIPOFF),
    (None, "", TIPOFF),
    (1, "TBD", TIPOFF),
    (1, "", None),
    (1, "", "2026-12-11T00:15:00Z"),
    (1, "", "2026-12-11T00:00:00Z"),
    (1, "", "2026-12-11T05:30:00Z"),
])
def test_ineligible_live_games(monkeypatch, legacy_schedule, status, text, tipoff):
    mock_board(monkeypatch, status, text, tipoff)
    assert ts.find_player_matchup(CURRY, NOW) == (None, False)


def test_unavailable_live_schedule_with_saved_games(monkeypatch, legacy_schedule):
    def saved(path, day):
        assert day == DAY
        return pd.DataFrame([{
            "game_id": GAME_ID, "status": "scheduled", "tipoff_utc": TIPOFF,
            "home_team_id": NUGGETS, "away_team_id": WARRIORS,
        }])

    def unavailable(key):
        raise ValueError("stale scoreboard")

    monkeypatch.setattr(nba, "_local_schedule", saved)
    monkeypatch.setattr(ts, "cached_live_scoreboard", unavailable)
    assert ts.find_player_matchup(CURRY, NOW) == (None, True)


@pytest.mark.parametrize(("ready", "status", "expected"), [
    (True, "scheduled", ("Denver Nuggets", False)),
    (True, "final", (None, False)),
    (False, "scheduled", (None, True)),
])
def test_coordinated_mode_uses_canonical_read(monkeypatch, ready, status, expected):
    monkeypatch.setenv("COURTVISION_COORDINATED_WORKERS", "true")
    monkeypatch.setattr(nba, "load_todays_matchups", lambda *_: pytest.fail("Legacy schedule read"))

    def read(day):
        assert day == DAY
        return [{
            "home_team_id": int(NUGGETS), "away_team_id": int(WARRIORS),
            "tipoff_utc": pd.Timestamp(TIPOFF), "status": status,
        }], {"ready": ready}

    monkeypatch.setattr(db, "read_schedule_day", read)
    matchup, unavailable = ts.find_player_matchup(CURRY, NOW)
    assert (matchup["opponent"] if matchup else None, unavailable) == expected


def test_coordinated_database_unavailable(monkeypatch):
    monkeypatch.setenv("COURTVISION_COORDINATED_WORKERS", "true")
    monkeypatch.setattr(nba, "load_todays_matchups", lambda *_: pytest.fail("Legacy schedule read"))

    def unavailable(day):
        raise db.HistoryUnavailable("canonical schedule unavailable")

    monkeypatch.setattr(db, "read_schedule_day", unavailable)
    assert ts.find_player_matchup(CURRY, NOW) == (None, True)
