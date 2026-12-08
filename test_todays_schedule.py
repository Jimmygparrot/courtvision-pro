import pandas as pd

import todays_schedule as ts


def test_format_tipoff_converts_to_eastern():
    assert ts.format_tipoff("2026-11-22T00:30:00Z") == "7:30 PM ET"
    assert ts.format_tipoff("2026-07-01T23:00:00Z") == "7:00 PM ET"
    assert ts.format_tipoff(None) == "TBD"


def test_eastern_today_uses_eastern_midnight_not_utc(monkeypatch):
    from datetime import datetime, timezone, date

    class FrozenDatetime(datetime):
        instant = datetime(2026, 12, 7, 0, 30, tzinfo=timezone.utc)

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz)

    monkeypatch.setattr(ts, "datetime", FrozenDatetime)
    assert ts.eastern_today() == date(2026, 12, 6)
    FrozenDatetime.instant = datetime(2026, 12, 7, 5, 0, tzinfo=timezone.utc)
    assert ts.eastern_today() == date(2026, 12, 7)


def test_rows_sorted_and_formatted(monkeypatch):
    games = pd.DataFrame({
        "away_team": ["B", "A"],
        "home_team": ["D", "C"],
        "away_team_id": ["1610612752", "1610612752"],
        "home_team_id": ["1610612738", "1610612738"],
        "tipoff_utc": ["2026-11-23T02:00:00Z", "2026-11-23T00:00:00Z"],
    })
    monkeypatch.setattr(
        "nba_predictions.load_todays_matchups",
        lambda d: (games, "x", None),
    )
    rows, error = ts.fetch_schedule_rows(None)
    assert not error
    assert [r["Away"] for r in rows] == ["A", "B"]
    assert rows[0]["Tipoff"] == "7:00 PM ET"


def test_unresolved_or_invalid_team_names_display_as_tbd(monkeypatch):
    games = pd.DataFrame([
        {"game_id": "1", "away_team_id": "0", "away_team": "nan nan",
         "home_team_id": "1610612738", "home_team": "Boston Celtics",
         "tipoff_utc": "2026-11-23T00:00:00Z"},
        {"game_id": "2", "away_team_id": "1610612752", "away_team": None,
         "home_team_id": "999999999", "home_team": "Unknown Team",
         "tipoff_utc": "2026-11-23T01:00:00Z"},
    ])
    monkeypatch.setattr("nba_predictions.load_todays_matchups", lambda d: (games, "x", None))
    rows, error = ts.fetch_schedule_rows(None)
    assert not error
    assert (rows[0]["Away"], rows[0]["Home"]) == ("TBD", "Boston Celtics")
    assert (rows[1]["Away"], rows[1]["Home"]) == ("TBD", "TBD")


def test_empty_and_failure(monkeypatch):
    monkeypatch.setattr(
        "nba_predictions.load_todays_matchups",
        lambda d: (pd.DataFrame(), "NBA scoreboard", None),
    )
    assert ts.fetch_schedule_rows(None) == ([], False)

    monkeypatch.setattr(
        "nba_predictions.load_todays_matchups",
        lambda d: (pd.DataFrame(), "unavailable", "could not be loaded (X)."),
    )
    assert ts.fetch_schedule_rows(None) == ([], True)

    def boom(d):
        raise RuntimeError

    monkeypatch.setattr("nba_predictions.load_todays_matchups", boom)
    assert ts.fetch_schedule_rows(None) == ([], True)


def test_confirmed_scoreboard_off_day_shows_no_games_without_error(monkeypatch, tmp_path):
    import nba_predictions as nba

    path = tmp_path / "schedule.csv"
    pd.DataFrame([{
        "gameId": f"g{i}", "gameDateTimeUTC": tipoff, "gameStatus": 1,
        "homeTeam_teamId": 1, "homeTeam_teamCity": "A", "homeTeam_teamName": "B",
        "awayTeam_teamId": 2, "awayTeam_teamCity": "C", "awayTeam_teamName": "D",
    } for i, tipoff in enumerate(["2026-11-25T23:00:00Z", "2026-11-28T00:00:00Z"])]
    ).to_csv(path, index=False)

    monkeypatch.setattr(nba, "_scoreboard_schedule", lambda *args: pd.DataFrame())
    real = nba.load_todays_matchups
    monkeypatch.setattr(
        nba, "load_todays_matchups", lambda d: real(d, path)
    )
    import datetime as dt

    assert ts.fetch_schedule_rows(dt.date(2026, 11, 26)) == ([], False)


def _g(status, text="", period=0, clock="", a=0, h=0):
    return {"gameStatus": status, "gameStatusText": text, "period": period,
            "gameClock": clock, "awayTeam": {"score": a}, "homeTeam": {"score": h}}


def test_live_display_states():
    assert ts.live_display(_g(1, "7:00 pm ET"), "7:00 PM ET") == ("", "7:00 PM ET")
    assert ts.live_display(_g(2, "Q3 5:42", 3, "PT05M42.00S", 70, 75), "x") == ("70-75", "Q3 5:42")
    assert ts.live_display(_g(2, "Half", 2, "PT00M00.00S", 50, 55), "x") == ("50-55", "Halftime")
    assert ts.live_display(_g(3, "Final", 4, "", 100, 98), "x") == ("100-98", "Final")
    assert ts.live_display(_g(3, "Final/OT", 5, "", 110, 108), "x")[1] == "Final/OT"
    assert ts.live_display(_g(None), "x") == ("", "Status unavailable")


def test_build_rows_merges_live_by_game_id():
    rows = [{"game_id": "0022600001", "Away": "A", "Home": "B", "Tipoff": "7:00 PM ET"},
            {"game_id": "0022600002", "Away": "C", "Home": "D", "Tipoff": "9:00 PM ET"}]
    out = ts.build_display_rows(rows, {"0022600001": _g(3, "Final", 4, "", 90, 80)})
    assert out[0]["Score"] == "90-80" and out[0]["Status"] == "Final"
    assert out[1] == {"Away": "C", "Home": "D", "Score": "", "Status": "9:00 PM ET"}
    assert ts.has_active_games({"x": _g(2, "Half")})
    assert not ts.has_active_games({"x": _g(3, "Final")})


def test_stale_scoreboard_rejected(monkeypatch):
    import datetime as dt
    import nba_api.live.nba.endpoints.scoreboard as sb

    class Fake:
        def __init__(self, *a, **k): pass
        def get_dict(self):
            return {"scoreboard": {"gameDate": "2026-11-21", "games": [{"gameId": "1"}]}}

    monkeypatch.setattr(sb, "ScoreBoard", Fake)
    try:
        ts.fetch_live_scoreboard(dt.date(2026, 11, 22))
        assert False
    except ValueError:
        pass
    assert "0000000001" in ts.fetch_live_scoreboard(dt.date(2026, 11, 21))


def test_api_failure_renders_schedule_without_crash(monkeypatch):
    from streamlit.testing.v1 import AppTest

    monkeypatch.setattr(ts, "cached_schedule_rows", lambda k: [
        {"game_id": "0022600001", "Away": "A", "Home": "B", "Tipoff": "7:00 PM ET"}])
    def boom(k):
        raise RuntimeError("down")
    monkeypatch.setattr(ts, "cached_live_scoreboard", boom)

    def app():
        import todays_schedule as t
        t.render_todays_schedule()

    at = AppTest.from_function(app, default_timeout=60).run()
    assert not at.exception
    assert len(at.dataframe) == 1
    assert any("unavailable" in c.value for c in at.caption)


def test_live_schedule_renders_missing_games_and_refreshes_before_tipoff(monkeypatch):
    from datetime import date, datetime
    from streamlit.testing.v1 import AppTest
    import streamlit as st

    game = {
        "gameId": "22601234", "gameTimeUTC": "2026-12-07T00:30:00Z",
        "gameStatus": 1, "homeTeam": {"teamId": 1610612738, "score": 0},
        "awayTeam": {"teamId": 1610612752, "score": 0},
    }
    monkeypatch.setattr(ts, "eastern_today", lambda: date(2026, 12, 6))
    monkeypatch.setattr(ts, "cached_live_scoreboard", lambda key: {
        "games": {"0022601234": game}, "updated": datetime(2026, 12, 6, 12),
    })
    monkeypatch.setattr(ts, "cached_saved_matchups", lambda key: ts.pd.DataFrame())
    original_fragment = st.fragment
    intervals = []

    def fragment(*args, **kwargs):
        intervals.append(kwargs.get("run_every"))
        return original_fragment(*args, **kwargs)

    monkeypatch.setattr(st, "fragment", fragment)

    def app():
        import todays_schedule
        todays_schedule.render_todays_schedule()

    at = AppTest.from_function(app).run()
    assert not at.exception
    assert intervals == [60]
    assert at.dataframe[0].value.to_dict("records") == [{
        "Away": "New York Knicks", "Home": "Boston Celtics",
        "Score": "", "Status": "7:30 PM ET",
    }]
    game["gameStatus"] = 2
    game["gameStatusText"] = "Half"
    game["awayTeam"]["score"] = 50
    game["homeTeam"]["score"] = 55
    at.run()
    assert not at.exception
    assert at.dataframe[0].value.iloc[0]["Status"] == "Halftime"
    assert at.dataframe[0].value.iloc[0]["Score"] == "50-55"
    game["gameStatus"] = 3
    game["period"] = 4
    at.run()
    assert not at.exception
    assert at.dataframe[0].value.iloc[0]["Status"] == "Final"
    assert at.dataframe[0].value.iloc[0]["Score"] == "50-55"


def test_fragment_rolls_over_at_eastern_midnight_and_does_not_reuse_stale_board(monkeypatch):
    from datetime import date, datetime
    from streamlit.testing.v1 import AppTest

    day = [date(2026, 12, 6)]
    calls = []
    monkeypatch.setattr(ts, "eastern_today", lambda: day[0])
    monkeypatch.setattr(ts, "cached_schedule_rows", lambda key: [])

    def board(key):
        calls.append(key)
        if key == "2026-12-07":
            raise TimeoutError("down")
        return {"games": {}, "updated": datetime(2026, 12, 6, 23)}

    monkeypatch.setattr(ts, "cached_live_scoreboard", board)

    def app():
        import todays_schedule
        todays_schedule.render_todays_schedule()

    at = AppTest.from_function(app).run()
    assert any(ts.NO_GAMES_MESSAGE in item.value for item in at.markdown)
    day[0] = date(2026, 12, 7)
    at.run()
    assert not at.exception
    assert any(ts.UNAVAILABLE_MESSAGE in item.value for item in at.info)
    assert calls == ["2026-12-06", "2026-12-07"]


def test_empty_live_board_and_failure_have_distinct_messages(monkeypatch):
    from datetime import datetime
    from streamlit.testing.v1 import AppTest

    monkeypatch.setattr(ts, "cached_schedule_rows", lambda key: [])
    monkeypatch.setattr(ts, "cached_live_scoreboard", lambda key: {
        "games": {}, "updated": datetime.now(ts.EASTERN),
    })

    def app():
        import todays_schedule
        todays_schedule.render_todays_schedule()

    at = AppTest.from_function(app).run()
    assert not at.exception
    assert any(ts.NO_GAMES_MESSAGE in item.value for item in at.markdown)

    def unavailable(key):
        raise TimeoutError("down")

    monkeypatch.setattr(ts, "cached_live_scoreboard", unavailable)
    at = AppTest.from_function(app).run()
    assert not at.exception
    assert any(ts.UNAVAILABLE_MESSAGE in item.value for item in at.info)


def test_stale_empty_board_does_not_confirm_an_off_day(monkeypatch):
    from datetime import datetime
    from streamlit.testing.v1 import AppTest

    monkeypatch.setattr(ts, "cached_schedule_rows", lambda key: [])
    monkeypatch.setattr(ts, "cached_live_scoreboard", lambda key: {
        "games": {}, "updated": datetime.now(ts.EASTERN),
    })

    def app():
        import todays_schedule
        todays_schedule.render_todays_schedule()

    at = AppTest.from_function(app).run()
    assert any(ts.NO_GAMES_MESSAGE in item.value for item in at.markdown)

    def unavailable(key):
        raise TimeoutError("down")

    monkeypatch.setattr(ts, "cached_live_scoreboard", unavailable)
    at.run()
    assert not at.exception
    assert any(ts.UNAVAILABLE_MESSAGE in item.value for item in at.info)


def test_dashboard_falls_back_to_official_games_page(monkeypatch):
    from datetime import date

    import requests
    from nba_api.live.nba.endpoints import scoreboard

    import canonical_schedule

    day = date(2026, 12, 4)
    game = _g(3, period=4, a=101, h=110)

    def blocked(**_):
        raise requests.ConnectionError("CDN unreachable")

    def parse(html, requested, season):
        assert (html, requested, season) == ("official scoreboard", day, "2026-27")
        return {"0022600390": game}

    monkeypatch.setattr(scoreboard, "ScoreBoard", blocked)
    monkeypatch.setattr(canonical_schedule, "fetch_games_page", lambda _: "official scoreboard")
    monkeypatch.setattr(canonical_schedule, "page_scoreboard", parse)
    board = ts.fetch_live_scoreboard(day)
    assert ts.live_display(board["0022600390"], "") == ("101-110", "Final")


def test_live_scoreboard_requires_explicit_games_list(monkeypatch):
    import datetime as dt
    import pytest
    import nba_api.live.nba.endpoints.scoreboard as sb

    class Fake:
        def __init__(self, *args, **kwargs):
            pass

        def get_dict(self):
            return {"scoreboard": {"gameDate": "2026-12-06"}}

    monkeypatch.setattr(sb, "ScoreBoard", Fake)
    with pytest.raises(KeyError):
        ts.fetch_live_scoreboard(dt.date(2026, 12, 6))
