"""Data freshness dashboard and outdated-data warnings."""
import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import db
import freshness
import nba_predictions

TODAY = date(2026, 12, 3)


def write_player_csv(folder, player_id, *dates):
    folder.mkdir(parents=True, exist_ok=True)
    rows = ["SEASON_ID,Player_ID,Game_ID,GAME_DATE,MATCHUP,WL"]
    rows += [f'22026,{player_id},00226{i:05d},"{d}",A @ B,W'
             for i, d in enumerate(dates)]
    (folder / f"{player_id}.csv").write_text("\n".join(rows), encoding="utf-8")


def write_status(root, refresh=None, settlement=None):
    (root / "data").mkdir(parents=True, exist_ok=True)
    if refresh is not None:
        (root / freshness.REFRESH_STATUS).write_text(json.dumps(refresh))
    if settlement is not None:
        (root / freshness.SETTLEMENT_STATUS).write_text(json.dumps(settlement))


GOOD_ATTRS = {"latest_game_date": "2026-12-02", "complete_through": "2026-12-02"}


# --- parsing and scanning ------------------------------------------------------

def test_dates_in_every_file_format_are_read():
    assert freshness.parse_date("Dec 01, 2026") == date(2026, 12, 1)
    assert freshness.parse_date("Nov 5, 2026") == date(2026, 11, 5)
    assert freshness.parse_date("2026-12-02") == date(2026, 12, 2)
    assert freshness.parse_date("2026-12-02T10:00:00+00:00") == date(2026, 12, 2)
    assert freshness.parse_date(date(2026, 1, 2)) == date(2026, 1, 2)
    for bad in (None, "", "soon", "13/45/2026"):
        assert freshness.parse_date(bad) is None


def test_latest_player_date_is_the_newest_across_all_files(tmp_path):
    folder = tmp_path / "players"
    write_player_csv(folder, 1, "Nov 20, 2026", "Nov 18, 2026")
    write_player_csv(folder, 2, "Dec 01, 2026", "Nov 29, 2026")
    write_player_csv(folder, 3, "Nov 25, 2026")
    (folder / "broken.csv").write_bytes(b"\xff\xfe\x00bad")

    assert freshness.latest_player_game_date(folder) == date(2026, 12, 1)


def test_missing_or_empty_player_folder_gives_no_date(tmp_path):
    assert freshness.latest_player_game_date(tmp_path / "nope") is None
    (tmp_path / "empty").mkdir()
    assert freshness.latest_player_game_date(tmp_path / "empty") is None


def test_pending_summary_counts_overdue_and_stuck():
    rows = [{"game_date": "2026-12-03"}, {"game_date": "2026-12-02"},
            {"game_date": "2026-12-01"}, {"game_date": "2026-11-20"},
            {"game_date": "garbage"}]
    assert freshness.summarize_pending(rows, TODAY) == (5, 4, 3)
    assert freshness.summarize_pending([], TODAY) == (0, 0, 0)
    assert freshness.summarize_pending(None, TODAY) == (0, 0, 0)


# --- the report ----------------------------------------------------------------

def test_a_current_system_has_no_warnings(tmp_path):
    write_status(tmp_path, refresh={
        "last_successful_update": {"utc": "2026-12-03T16:00:00Z"},
        "last_errors": []}, settlement={
        "last_settlement": {"utc": "2026-12-03T05:00:00Z", "games_settled": 3},
        "last_error": None})

    report = freshness.build_report(
        tmp_path, TODAY, GOOD_ATTRS,
        pending_rows=[{"game_date": "2026-12-03"}],
        player_latest=date(2026, 12, 1))

    assert report.warnings == [] and not report.outdated
    assert report.player_latest == date(2026, 12, 1)
    assert report.results_latest == date(2026, 12, 2)
    assert report.results_confirmed_through == date(2026, 12, 2)
    assert report.last_update_utc == "2026-12-03T16:00:00Z"
    assert report.last_settlement_utc == "2026-12-03T05:00:00Z"
    assert (report.pending_total, report.pending_overdue) == (1, 0)


def test_outdated_player_statistics_warn_with_the_actual_date(tmp_path):
    report = freshness.build_report(
        tmp_path, TODAY, GOOD_ATTRS, [], player_latest=date(2026, 11, 20))

    assert report.outdated
    message = next(w for w in report.warnings if "Player statistics" in w)
    assert "Nov 20, 2026" in message and "13 days ago" in message


def test_the_december_2_failure_is_visible_as_a_results_warning(tmp_path):
    stuck = {"latest_game_date": "2026-12-01", "complete_through": "2026-12-01"}

    report = freshness.build_report(
        tmp_path, TODAY, stuck, [], player_latest=date(2026, 12, 1))

    assert any("confirmed only through Dec 1, 2026" in w
               for w in report.warnings)


def test_predictions_stuck_for_days_warn(tmp_path):
    report = freshness.build_report(
        tmp_path, TODAY, GOOD_ATTRS,
        [{"game_date": "2026-12-01"}, {"game_date": "2026-12-03"}],
        player_latest=date(2026, 12, 1))

    assert report.pending_stuck == 1
    assert any("1 prediction(s) from more than 2 days ago" in w
               for w in report.warnings)


# --- the results gap is explained, and pending games are not a warning ----------

WAITING = [{"game_id": "0022600338", "date": "2026-12-03",
            "game": "POR @ GSW", "reason": "not final yet"}]


def test_a_stale_results_warning_names_the_games_it_is_waiting_on(tmp_path):
    attrs = {"latest_game_date": "2026-12-03", "complete_through": "2026-12-01",
             "results_pending": WAITING}

    report = freshness.build_report(tmp_path, TODAY, attrs, [],
                                    player_latest=date(2026, 12, 2))

    message = next(w for w in report.warnings if "confirmed only through" in w)
    assert "Dec 1, 2026" in message
    assert "Waiting on 1 game(s): Dec 3 POR @ GSW (not final yet)." in message


def test_a_stale_results_warning_says_when_espn_could_not_be_reached(tmp_path):
    attrs = {"latest_game_date": "2026-12-03", "complete_through": "2026-12-01",
             "results_days_failed": ["2026-12-02"]}

    report = freshness.build_report(tmp_path, TODAY, attrs, [],
                                    player_latest=date(2026, 12, 2))

    message = next(w for w in report.warnings if "confirmed only through" in w)
    assert "ESPN could not be reached for Dec 2 (temporary)" in message


def test_games_still_in_progress_are_listed_but_do_not_make_results_look_stale(tmp_path):
    attrs = {**GOOD_ATTRS, "latest_game_date": "2026-12-03",
             "results_pending": WAITING}

    report = freshness.build_report(tmp_path, TODAY, attrs, [],
                                    player_latest=date(2026, 12, 2))

    assert report.warnings == []
    assert [w["game"] for w in report.results_waiting] == ["POR @ GSW"]


def test_pending_games_are_shown_in_the_dashboard_without_a_warning():
    app = run_render(waiting=WAITING)

    captions = " ".join(c.value for c in app.caption)
    assert not app.warning
    assert "Dec 3 POR @ GSW (not final yet)" in captions
    assert "predictions stay pending" in captions


def test_degraded_results_are_rechecked_only_after_the_minimum_age():
    stale = {"is_stale": True, "loaded_at": 1000.0}
    failed_day = {"is_stale": False, "results_days_failed": ["2026-12-02"],
                  "loaded_at": 1000.0}
    healthy = {"is_stale": False, "loaded_at": 1000.0}

    assert not freshness.should_reload(stale, 1000 + 60)       # too soon
    assert freshness.should_reload(stale, 1000 + 121)
    assert freshness.should_reload(failed_day, 1000 + 121)
    assert not freshness.should_reload(healthy, 1000 + 99999)  # fine for the hour
    assert not freshness.should_reload({"is_stale": True}, 5000)  # unstamped
    assert not freshness.should_reload(None, 5000)


def test_unknown_dates_warn_instead_of_being_assumed_fine(tmp_path):
    report = freshness.build_report(tmp_path, TODAY, None, None)

    assert report.player_latest is None and report.results_latest is None
    assert any("player statistics could not be determined" in w
               for w in report.warnings)
    assert any("completed game results could not be determined" in w
               for w in report.warnings)
    assert report.pending_total is None  # database unreadable: not invented


def test_update_and_settlement_errors_are_reported_with_their_source(tmp_path):
    write_status(
        tmp_path,
        refresh={"last_errors": [{
            "component": "team_results", "message": "ESPN results unavailable",
            "first_seen_utc": "2026-12-03T12:00:00Z"}]},
        settlement={"last_error": {
            "message": "Prediction database unavailable",
            "first_seen_utc": "2026-12-03T13:00:00Z"}})

    report = freshness.build_report(
        tmp_path, TODAY, GOOD_ATTRS, [], player_latest=TODAY)

    assert [e["component"] for e in report.errors] == [
        "team_results", "settlement"]
    assert any("last data update reported an error" in w
               for w in report.warnings)


def test_files_are_the_fallback_when_the_loader_gives_no_metadata(tmp_path):
    write_status(tmp_path, refresh={
        "team_results": {"latest_game_date": "2026-12-02",
                         "complete_through": "2026-12-02"},
        "player_stats": {"source_latest_game_date": "2026-12-01"}})

    report = freshness.build_report(tmp_path, TODAY, None, [])

    assert report.results_latest == date(2026, 12, 2)
    assert report.player_latest == date(2026, 12, 1)
    assert report.warnings == []


# --- display ------------------------------------------------------------------

def render_script(report_json):
    import json as _json
    from datetime import date as _date
    import freshness as _f

    data = _json.loads(report_json)
    report = _f.FreshnessReport(
        today=_date.fromisoformat(data["today"]),
        player_latest=_f.parse_date(data["player_latest"]),
        results_latest=_f.parse_date(data["results_latest"]),
        results_confirmed_through=_f.parse_date(data["confirmed"]),
        last_update_utc=data["last_update"],
        last_settlement_utc=data["last_settlement"],
        pending_total=data["pending_total"],
        pending_overdue=data["pending_overdue"],
        errors=data["errors"], warnings=data["warnings"],
        results_waiting=data.get("waiting", []))
    _f.render_freshness(report)


def run_render(**overrides):
    base = {"today": "2026-12-03", "player_latest": "2026-12-01",
            "results_latest": "2026-12-02", "confirmed": "2026-12-02",
            "last_update": "2026-12-03T16:00:00Z",
            "last_settlement": "2026-12-03T05:00:00Z", "pending_total": 2,
            "pending_overdue": 1, "errors": [], "warnings": []}
    base.update(overrides)
    app = AppTest.from_function(render_script, args=(json.dumps(base),),
                                default_timeout=20)
    return app.run()


def test_dashboard_shows_every_required_item():
    app = run_render()

    assert not app.exception
    metrics = {m.label: m.value for m in app.metric}
    assert metrics["Player statistics through"] == "Dec 1, 2026"
    assert metrics["Game results through"] == "Dec 2, 2026"
    assert metrics["Results confirmed through"] == "Dec 2, 2026"
    assert metrics["Pending predictions"] == "2"
    captions = " ".join(c.value for c in app.caption)
    assert "Last successful data update: Dec 3, 2026 11:00 AM ET" in captions
    assert "Last prediction settlement" in captions
    assert [s.value for s in app.success] == ["No update errors recorded."]
    assert [e.label for e in app.expander] == ["Data freshness"]


def test_dashboard_shows_the_last_update_error_and_warnings():
    app = run_render(
        errors=[{"component": "team_results", "message": "ESPN results unavailable",
                 "first_seen_utc": "2026-12-03T12:00:00Z"}],
        warnings=["Player statistics are outdated: the latest game is Nov 20."])

    assert [w.value for w in app.warning] == [
        "Player statistics are outdated: the latest game is Nov 20."]
    assert "Team Results: ESPN results unavailable" in app.error[0].value
    assert [e.label for e in app.expander] == ["Data freshness (needs attention)"]


def test_unavailable_pending_count_is_not_shown_as_zero():
    app = run_render(pending_total=None, pending_overdue=None)

    metrics = {m.label: m.value for m in app.metric}
    assert metrics["Pending predictions"] == "Unavailable"


# --- inside the real app --------------------------------------------------------

def run_app(monkeypatch, view, results, pending):
    loader = results if callable(results) else (lambda: results)
    monkeypatch.setattr(db, "read_pending", lambda *a, **k: pending)
    monkeypatch.setattr(nba_predictions, "load_current_season_team_games", loader)
    monkeypatch.setattr(nba_predictions, "load_previous_season_team_games",
                        lambda: pd.DataFrame())
    monkeypatch.setattr(nba_predictions, "load_todays_matchups",
                        lambda d: (pd.DataFrame(), "test", None))
    monkeypatch.setattr(nba_predictions, "read_prediction_history",
                        lambda: pd.DataFrame())
    monkeypatch.setattr(nba_predictions, "update_prediction_results",
                        lambda *a, **k: 0)
    st.cache_data.clear()
    app = AppTest.from_file(str(Path(__file__).with_name("app.py")),
                            default_timeout=60)
    app.session_state["cv_authenticated"] = True
    app.session_state["cv_dashboard_view"] = view
    return app.run()


def results_with(latest, through):
    frame = pd.DataFrame([{"TEAM_ID": "1", "GAME_DATE": latest, "WL": "W"}])
    frame.attrs.update({"latest_game_date": latest, "complete_through": through,
                        "is_stale": False, "source": "test", "warning": None})
    return frame


def test_prediction_history_view_shows_the_dashboard_and_the_stuck_warning(
    monkeypatch
):
    today = datetime.now(freshness.EASTERN).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    old = (today - timedelta(days=4)).isoformat()
    app = run_app(
        monkeypatch, "Prediction history",
        results_with(yesterday, yesterday),
        pending=[{"game_date": old, "home_team": "A", "away_team": "B"}])

    assert not app.exception
    assert any(e.label.startswith("Data freshness") for e in app.expander)
    warnings = " ".join(w.value for w in app.warning)
    assert "have no result yet" in warnings
    pending_metric = next(m for m in app.metric if m.label == "Pending predictions")
    assert pending_metric.value == "1"


def test_game_winners_view_warns_when_results_stopped_at_december_1(
    monkeypatch
):
    today = datetime.now(freshness.EASTERN).date()
    stuck_on = (today - timedelta(days=2)).isoformat()
    app = run_app(monkeypatch, "Game winners",
                  results_with(stuck_on, stuck_on), pending=[])

    warnings = " ".join(w.value for w in app.warning)
    assert "Game results are confirmed only through" in warnings


def degraded_results():
    """Results as served when ESPN failed for a day: confirmed only to Dec 1."""
    today = datetime.now(freshness.EASTERN).date()
    stuck = (today - timedelta(days=2)).isoformat()
    frame = results_with(stuck, stuck)
    frame.attrs.update(
        is_stale=True, results_days_failed=[stuck], results_pending=[],
        warning=f"Team results are confirmed only through {stuck}; newer games "
                "were not yet final. Details: ESPN could not be reached.")
    return frame


def healthy_results():
    today = datetime.now(freshness.EASTERN).date()
    yesterday = (today - timedelta(days=1)).isoformat()
    return results_with(yesterday, yesterday)


def sequenced_loader(*frames):
    calls = []

    def load():
        calls.append(1)
        return frames[min(len(calls), len(frames)) - 1]

    return load, calls


def test_a_degraded_result_is_rechecked_instead_of_served_for_the_whole_hour(
    monkeypatch
):
    loader, calls = sequenced_loader(degraded_results(), healthy_results())
    monkeypatch.setattr(freshness, "DEGRADED_RECHECK_SECONDS", 0)

    app = run_app(monkeypatch, "Prediction history", loader, pending=[])

    assert not app.exception
    assert len(calls) == 2  # stale load, then an automatic recheck
    assert not any("confirmed only through" in w.value for w in app.warning)


def test_a_fresh_degraded_result_is_not_hammered_within_the_recheck_window(
    monkeypatch
):
    loader, calls = sequenced_loader(degraded_results(), healthy_results())

    app = run_app(monkeypatch, "Prediction history", loader, pending=[])

    assert len(calls) == 1
    assert any("confirmed only through" in w.value for w in app.warning)


def test_refresh_completed_game_results_reloads_and_clears_the_warning(monkeypatch):
    loader, calls = sequenced_loader(degraded_results(), healthy_results())
    app = run_app(monkeypatch, "Prediction history", loader, pending=[])
    assert any("confirmed only through" in w.value for w in app.warning)

    app.button(key="cv_refresh_prediction_history").click().run()

    assert not app.exception
    assert len(calls) == 2
    assert not any("confirmed only through" in w.value for w in app.warning)
    assert not any("Game results are confirmed only through" in w.value
                   for w in app.warning)


def test_player_props_view_shows_the_dashboard_too(monkeypatch):
    app = run_app(monkeypatch, "Player props", results_with("2026-12-01", "2026-12-01"),
                  pending=[])

    assert not app.exception
    assert any(e.label.startswith("Data freshness") for e in app.expander)


def test_a_database_outage_does_not_break_the_page(monkeypatch):
    def down(*a, **k):
        raise db.HistoryUnavailable("Could not connect")

    monkeypatch.setattr(db, "read_pending", down)
    monkeypatch.setattr(nba_predictions, "load_current_season_team_games",
                        lambda: results_with("2026-12-01", "2026-12-01"))
    st.cache_data.clear()
    app = AppTest.from_file(str(Path(__file__).with_name("app.py")),
                            default_timeout=60)
    app.session_state["cv_authenticated"] = True
    app.session_state["cv_dashboard_view"] = "Player props"
    app.run()

    assert not app.exception
    pending_metric = next(m for m in app.metric if m.label == "Pending predictions")
    assert pending_metric.value == "Unavailable"
