from datetime import date

import pytest

import schedule_refresh
from test_espn_results import board, event, fetcher, scheduled

TODAY = date(2026, 12, 2)


def write_schedule(tmp_path, games, tipoffs):
    sched = scheduled(*games)
    sched["gameDateTimeUTC"] = [tipoffs[g[0]] for g in games]
    path = tmp_path / "nba_schedule_2026-27.csv"
    sched.to_csv(path, index=False)
    return path


GAMES = [
    ("0022600336", "2026-12-03", "ATL", "IND"),
    ("0022600337", "2026-12-03", "UTA", "HOU"),
    ("0022600340", "2026-12-05", "BOS", "CHA"),
]
TIPOFFS = {
    "0022600336": "2026-12-04T00:00:00Z",
    "0022600337": "2026-12-04T02:00:00Z",
    "0022600340": "2026-12-06T00:30:00Z",
}


def boards(**overrides):
    base = {
        date(2026, 12, 2): board(
            event("ATL", "IND", 0, 0, status="STATUS_SCHEDULED",
                  start="2026-12-03T01:00Z")),
        date(2026, 12, 3): board(
            event("UTA", "HOU", 0, 0, status="STATUS_SCHEDULED",
                  start="2026-12-04T02:00Z")),
        date(2026, 12, 5): board(
            event("BOS", "CHA", 0, 0, status="STATUS_SCHEDULED",
                  start="2026-12-06T00:30Z")),
    }
    base.update(overrides)
    return base


def test_a_moved_tipoff_is_corrected_and_nothing_else_changes(tmp_path):
    path = write_schedule(tmp_path, GAMES, TIPOFFS)
    before = path.read_text(encoding="utf-8").splitlines()

    result = schedule_refresh.refresh_schedule(
        path, TODAY, apply=True, fetch=fetcher(boards()))

    assert result["status"] == "updated" and result["updated"] is True
    assert [c["game_id"] for c in result["changes"]] == ["0022600336"]
    assert result["changes"][0]["from_date"] == "2026-12-03"
    assert result["changes"][0]["to_date"] == "2026-12-02"
    after = path.read_text(encoding="utf-8").splitlines()
    assert len(after) == len(before)
    changed = [i for i, (a, b) in enumerate(zip(before, after)) if a != b]
    assert changed == [1]
    assert "2026-12-03T01:00:00Z" in after[1]
    assert before[1].replace("2026-12-04T00:00:00Z", "2026-12-03T01:00:00Z") == after[1]


def test_a_second_run_changes_nothing_and_leaves_the_file_identical(tmp_path):
    path = write_schedule(tmp_path, GAMES, TIPOFFS)
    schedule_refresh.refresh_schedule(path, TODAY, True, fetch=fetcher(boards()))
    first = path.read_bytes()

    again = schedule_refresh.refresh_schedule(
        path, TODAY, True, fetch=fetcher(boards()))

    assert again["status"] == "up_to_date" and again["updated"] is False
    assert path.read_bytes() == first


def test_dry_run_reports_the_change_without_writing(tmp_path):
    path = write_schedule(tmp_path, GAMES, TIPOFFS)
    before = path.read_bytes()

    result = schedule_refresh.refresh_schedule(
        path, TODAY, False, fetch=fetcher(boards()))

    assert result["status"] == "updated" and result["updated"] is False
    assert len(result["changes"]) == 1
    assert path.read_bytes() == before


def test_small_time_differences_are_ignored(tmp_path):
    path = write_schedule(tmp_path, GAMES, TIPOFFS)
    near = boards()
    near[date(2026, 12, 3)] = board(
        event("UTA", "HOU", 0, 0, status="STATUS_SCHEDULED",
              start="2026-12-04T02:10Z"))  # 10 minutes off: below tolerance

    result = schedule_refresh.refresh_schedule(
        path, TODAY, True, fetch=fetcher(near))

    assert [c["game_id"] for c in result["changes"]] == ["0022600336"]


def test_espn_failure_leaves_the_schedule_untouched(tmp_path):
    path = write_schedule(tmp_path, GAMES, TIPOFFS)
    before = path.read_bytes()
    down = schedule_refresh.espn_results.EspnUnavailable("Timeout")

    result = schedule_refresh.refresh_schedule(
        path, TODAY, True, fetch=lambda day: (_ for _ in ()).throw(down))

    assert result["status"] == "error"
    assert "unavailable" in result["message"]
    assert path.read_bytes() == before


def test_an_implausible_number_of_corrections_is_refused(tmp_path, monkeypatch):
    path = write_schedule(tmp_path, GAMES, TIPOFFS)
    before = path.read_bytes()
    monkeypatch.setattr(schedule_refresh, "MAX_CHANGES", 0)

    result = schedule_refresh.refresh_schedule(
        path, TODAY, True, fetch=fetcher(boards()))

    assert result["status"] == "error" and "limit" in result["message"]
    assert path.read_bytes() == before


def test_unknown_espn_games_are_reported_never_added(tmp_path):
    path = write_schedule(tmp_path, GAMES, TIPOFFS)
    extra = boards()
    extra[date(2026, 12, 4)] = board(
        event("NYK", "CLE", 0, 0, status="STATUS_SCHEDULED",
              start="2026-12-05T00:00Z"))
    rows_before = len(path.read_text(encoding="utf-8").splitlines())

    result = schedule_refresh.refresh_schedule(
        path, TODAY, True, fetch=fetcher(extra))

    assert [u["game"] for u in result["unscheduled"]] == ["CLE @ NYK"]
    assert len(path.read_text(encoding="utf-8").splitlines()) == rows_before


def test_unreadable_schedule_is_reported(tmp_path):
    result = schedule_refresh.refresh_schedule(
        tmp_path / "missing.csv", TODAY, True, fetch=fetcher({}))

    assert result["status"] == "error"
    assert "unreadable" in result["message"]


@pytest.mark.parametrize("window_days", [1, 3])
def test_matching_uses_pairing_and_nearest_date(tmp_path, window_days):
    games = [("0022600336", "2026-12-03", "ATL", "IND"),
             ("0022600500", "2026-12-12", "ATL", "IND")]
    tipoffs = {"0022600336": "2026-12-04T00:00:00Z",
               "0022600500": "2026-12-13T00:00:00Z"}
    path = write_schedule(tmp_path, games, tipoffs)

    result = schedule_refresh.refresh_schedule(path, TODAY, True, fetch=fetcher({
        date(2026, 12, 2): board(event("ATL", "IND", 0, 0, status="STATUS_SCHEDULED",
                                       start="2026-12-03T01:00Z"))}))

    assert [c["game_id"] for c in result["changes"]] == ["0022600336"]
