"""Regression tests for the December 2, 2026 schedule mismatch.

On 2026-12-02 ESPN reported 11 finals while the saved schedule listed 9:
IND @ ATL and TOR @ SAS started at 2026-12-03T01:00Z (8 PM ET on Dec 2) but
the saved schedule placed them on Dec 3 ET. The old validator rejected the
whole day, so results (and every prediction settlement) stopped at Dec 1.
"""
from datetime import date

import pandas as pd

import espn_results
import nba_predictions
from test_espn_results import (
    board, event, fetcher, patch_loader, scheduled, team, write_loader_files,
)

DEC2_GAMES = [  # (id, ET date, home, away) as in the saved schedule
    ("0022600329", "2026-12-02", "BOS", "CHA"),
    ("0022600332", "2026-12-02", "NOP", "LAL"),
    ("0022600330", "2026-12-02", "DAL", "ORL"),
    ("0022600335", "2026-12-02", "LAC", "MIN"),
    ("0022600331", "2026-12-02", "MIL", "NYK"),
    ("0022600328", "2026-12-02", "PHI", "DEN"),
    ("0022600334", "2026-12-02", "PHX", "SAC"),
    ("0022600333", "2026-12-02", "OKC", "BKN"),
    ("0022600327", "2026-12-02", "DET", "MEM"),
    # Saved on Dec 3 ET, but actually played on Dec 2 at 8 PM ET.
    ("0022600336", "2026-12-03", "ATL", "IND"),
    ("0022600339", "2026-12-03", "SAS", "TOR"),
    # Genuinely played on Dec 3.
    ("0022600337", "2026-12-03", "UTA", "HOU"),
    ("0022600338", "2026-12-03", "GSW", "POR"),
]
EVENING = "2026-12-03T01:00Z"  # 8 PM ET on Dec 2


def dec2_schedule():
    sched = scheduled(*DEC2_GAMES)
    tipoffs = {
        "0022600336": "2026-12-04T00:00:00Z",
        "0022600339": "2026-12-04T01:00:00Z",
        "0022600337": "2026-12-04T02:00:00Z",
        "0022600338": "2026-12-04T02:30:00Z",
    }
    sched["gameDateTimeUTC"] = [
        tipoffs.get(game_id, f"{day}T23:30:00Z")
        for game_id, day, _, _ in DEC2_GAMES
    ]
    return sched


def dec2_boards(dec3_status="STATUS_SCHEDULED"):
    finals = [event(h, a, 110 + i, 100 + i)
              for i, (_, _, h, a) in enumerate(DEC2_GAMES[:9])]
    moved = [
        event("ATL", "IND", 120, 118, start=EVENING),
        event("SAS", "TOR", 101, 99, start=EVENING),
    ]
    return {
        date(2026, 12, 1): board(),
        date(2026, 12, 2): board(*finals, *moved),
        date(2026, 12, 3): board(
            event("UTA", "HOU", 0, 0, status=dec3_status),
            event("GSW", "POR", 0, 0, status=dec3_status),
        ),
    }


def reconcile(sched=None, boards=None, have=frozenset(), after=date(2026, 12, 1),
              through=date(2026, 12, 3)):
    return espn_results.reconcile_results(
        sched if sched is not None else dec2_schedule(), after, through,
        fetch=fetcher(boards or dec2_boards()), have_game_ids=have)


def test_december_2_is_no_longer_rejected_and_moved_games_are_recorded():
    out = reconcile()

    recorded = set(out.rows["GAME_ID"])
    assert {g[0] for g in DEC2_GAMES[:11]} == recorded
    assert len(out.rows) == 22  # two team rows per game
    assert out.unscheduled == []
    assert out.rejected == []


def test_moved_games_keep_the_nba_game_id_and_the_date_they_were_played():
    out = reconcile()
    rows = out.rows.set_index("GAME_ID")

    for game_id in ("0022600336", "0022600339"):
        assert (rows.loc[game_id, "GAME_DATE"] == "2026-12-02").all()
    assert {m["game_id"]: (m["scheduled_date"], m["played_date"])
            for m in out.moved} == {
        "0022600336": ("2026-12-03", "2026-12-02"),
        "0022600339": ("2026-12-03", "2026-12-02"),
    }
    atl = rows.loc["0022600336"].set_index("TEAM_ABBREVIATION")
    assert atl["WL"].to_dict() == {"ATL": "W", "IND": "L"}


def test_later_games_stay_unresolved_without_blocking_what_is_final():
    out = reconcile()

    assert out.complete_through == date(2026, 12, 2)
    assert sorted(u["game_id"] for u in out.unresolved) == [
        "0022600337", "0022600338"]
    assert not (set(out.rows["GAME_ID"]) & {"0022600337", "0022600338"})


def test_after_the_dec_3_games_finish_everything_is_confirmed():
    boards = dec2_boards()
    boards[date(2026, 12, 3)] = board(
        event("UTA", "HOU", 99, 101, start="2026-12-04T02:00Z"),
        event("GSW", "POR", 120, 90, start="2026-12-04T02:30Z"),
    )
    first = reconcile(boards=boards)
    assert first.complete_through == date(2026, 12, 3)
    assert len(first.rows) == 26

    # A later run that already has Dec 2 saved adds nothing twice.
    saved = set(first.rows["GAME_ID"])
    again = reconcile(boards=boards, have=saved)
    assert again.rows.empty
    assert again.complete_through == date(2026, 12, 3)
    assert again.unscheduled == []


def test_the_old_whole_day_rejection_cannot_come_back():
    # Nine scheduled Dec 2 games plus two extra finals used to mean zero rows.
    out = reconcile(through=date(2026, 12, 2))

    assert len(out.rows) == 22
    assert out.complete_through == date(2026, 12, 2)


def test_a_game_moved_to_a_day_with_no_scheduled_games_is_found():
    sched = scheduled(("0022600055", "2026-12-01", "PHI", "MIA"),
                      ("0022600056", "2026-12-04", "NYK", "CLE"))
    boards = {
        date(2026, 12, 1): board(),
        date(2026, 12, 2): board(event("PHI", "MIA", 111, 104,
                                       start="2026-12-03T00:30Z")),
    }

    out = espn_results.reconcile_results(
        sched, date(2026, 11, 30), date(2026, 12, 2), fetch=fetcher(boards))

    assert set(out.rows["GAME_ID"]) == {"0022600055"}
    assert out.moved[0]["played_date"] == "2026-12-02"
    assert out.complete_through == date(2026, 12, 2)


def test_dates_are_eastern_time_not_utc():
    sched = scheduled(("0022600055", "2026-11-21", "PHI", "MIA"))
    # 10:30 PM ET on Nov 21 is already Nov 22 in UTC.
    out = espn_results.reconcile_results(
        sched, date(2026, 11, 20), date(2026, 11, 21),
        fetch=fetcher({date(2026, 11, 21): board(
            event("PHI", "MIA", 111, 104, start="2026-11-22T03:30Z"))}))

    assert (out.rows["GAME_DATE"] == "2026-11-21").all()
    assert out.moved == []


def test_a_rematch_inside_the_window_takes_the_closest_scheduled_game():
    sched = scheduled(("0022600055", "2026-11-21", "PHI", "MIA"),
                      ("0022600070", "2026-11-23", "PHI", "MIA"))
    out = espn_results.reconcile_results(
        sched, date(2026, 11, 20), date(2026, 11, 23),
        fetch=fetcher({date(2026, 11, 23): board(event("PHI", "MIA", 90, 95)),
                       date(2026, 11, 21): board(),
                       date(2026, 11, 22): board(), }))

    assert set(out.rows["GAME_ID"]) == {"0022600070"}
    assert out.moved == []
    assert [u["game_id"] for u in out.unresolved] == ["0022600055"]


def _rival_run(have=frozenset()):
    # Same pairing scheduled on the 21st and 22nd; ESPN's only final is the 23rd.
    sched = scheduled(("0022600055", "2026-11-21", "PHI", "MIA"),
                      ("0022600056", "2026-11-22", "PHI", "MIA"))
    return espn_results.reconcile_results(
        sched, date(2026, 11, 20), date(2026, 11, 23),
        fetch=fetcher({date(2026, 11, 23): board(event("PHI", "MIA", 90, 95))}),
        have_game_ids=have)


def test_an_off_date_final_with_two_open_candidates_is_not_guessed():
    out = _rival_run()

    assert out.rows.empty
    assert {u["game_id"] for u in out.unresolved} == {"0022600055", "0022600056"}
    assert len(out.unscheduled) == 1


def test_an_off_date_final_is_matched_when_the_rival_already_has_a_result():
    out = _rival_run(have={"0022600055"})

    assert set(out.rows["GAME_ID"]) == {"0022600056"}


def test_finals_that_match_already_saved_games_are_not_flagged():
    sched = scheduled(("0022600055", "2026-11-21", "PHI", "MIA"),
                      ("0022600056", "2026-11-22", "NYK", "CLE"))
    out = espn_results.reconcile_results(
        sched, date(2026, 11, 20), date(2026, 11, 22),
        fetch=fetcher({
            date(2026, 11, 21): board(event("PHI", "MIA", 111, 104)),
            date(2026, 11, 22): board(event("NYK", "CLE", 121, 102))}),
        have_game_ids={"0022600055"})

    assert set(out.rows["GAME_ID"]) == {"0022600056"}
    assert out.unscheduled == []


def test_a_postponed_game_is_excused_and_does_not_hold_back_later_days():
    sched = scheduled(("0022600055", "2026-11-21", "PHI", "MIA"),
                      ("0022600056", "2026-11-22", "NYK", "CLE"))
    out = espn_results.reconcile_results(
        sched, date(2026, 11, 20), date(2026, 11, 22),
        fetch=fetcher({
            date(2026, 11, 21): board(event("PHI", "MIA", 0, 0,
                                            status="STATUS_POSTPONED")),
            date(2026, 11, 22): board(event("NYK", "CLE", 121, 102))}))

    assert [e["game_id"] for e in out.excused] == ["0022600055"]
    assert out.complete_through == date(2026, 11, 22)
    assert set(out.rows["GAME_ID"]) == {"0022600056"}


def test_a_game_with_no_trace_is_only_excused_after_the_grace_period():
    sched = scheduled(("0022600055", "2026-11-21", "PHI", "MIA"))
    empty = {date(2026, 11, d): board() for d in range(18, 30)}

    soon = espn_results.reconcile_results(
        sched, date(2026, 11, 20), date(2026, 11, 22), fetch=fetcher(empty))
    later = espn_results.reconcile_results(
        sched, date(2026, 11, 20), date(2026, 11, 28), fetch=fetcher(empty))

    assert [u["game_id"] for u in soon.unresolved] == ["0022600055"]
    assert soon.complete_through == date(2026, 11, 20)
    assert [e["game_id"] for e in later.excused] == ["0022600055"]
    assert later.unresolved == []
    assert later.complete_through == date(2026, 11, 28)


def test_an_in_progress_game_is_not_treated_as_resolved():
    sched = scheduled(("0022600055", "2026-11-21", "PHI", "MIA"))
    out = espn_results.reconcile_results(
        sched, date(2026, 11, 20), date(2026, 11, 21),
        fetch=fetcher({date(2026, 11, 21): board(
            event("PHI", "MIA", 50, 48, status="STATUS_IN_PROGRESS"))}))

    assert out.rows.empty
    assert out.unresolved[0]["reason"] == "not final yet"
    assert out.complete_through == date(2026, 11, 20)


def test_one_malformed_event_does_not_discard_the_rest_of_the_day():
    sched = scheduled(("0022600055", "2026-11-21", "PHI", "MIA"),
                      ("0022600056", "2026-11-21", "NYK", "CLE"))
    broken = {"competitions": []}
    out = espn_results.reconcile_results(
        sched, date(2026, 11, 20), date(2026, 11, 21),
        fetch=fetcher({date(2026, 11, 21): board(
            broken, event("PHI", "MIA", 111, 104), event("NYK", "CLE", 121, 102))}))

    assert len(out.rows) == 4
    assert out.rejected[0]["reason"].startswith("unreadable event")


def test_repeated_failures_stop_the_scan_but_keep_confirmed_days():
    sched = scheduled(("0022600055", "2026-11-21", "PHI", "MIA"),
                      ("0022600056", "2026-11-22", "NYK", "CLE"),
                      ("0022600057", "2026-11-23", "CHA", "CHI"),
                      ("0022600058", "2026-11-24", "DEN", "LAL"))
    down = espn_results.EspnUnavailable("Timeout")
    out = espn_results.reconcile_results(
        sched, date(2026, 11, 20), date(2026, 11, 24),
        fetch=fetcher({
            date(2026, 11, 21): board(event("PHI", "MIA", 111, 104)),
            date(2026, 11, 22): down, date(2026, 11, 23): down,
            date(2026, 11, 24): board(event("DEN", "LAL", 100, 90))}))

    assert set(out.rows["GAME_ID"]) == {"0022600055"}
    assert out.complete_through == date(2026, 11, 21)
    assert out.days_failed == ["2026-11-22", "2026-11-23"]


def test_scan_start_revisits_a_recent_gap_but_ignores_old_ones():
    sched = scheduled(("0022600010", "2026-10-25", "PHI", "MIA"),
                      ("0022600055", "2026-11-18", "NYK", "CLE"),
                      ("0022600056", "2026-11-20", "CHA", "CHI"))
    have = {"0022600056"}

    start = espn_results.scan_start(sched, have, date(2026, 11, 20),
                                    date(2026, 11, 23))

    assert start == date(2026, 11, 17)  # the Nov 18 gap, not the Oct 25 one
    assert espn_results.scan_start(
        sched, {"0022600055", "0022600056"}, date(2026, 11, 20),
        date(2026, 11, 23)) == date(2026, 11, 20)


# --- through the app's results loader ---------------------------------------

def test_loader_gets_the_dec_2_winners_under_the_saved_schedule_ids(
    monkeypatch, tmp_path
):
    write_loader_files(tmp_path, "2026-11-30", dec2_schedule())
    patch_loader(monkeypatch, tmp_path, date(2026, 12, 3), dec2_boards())

    results = nba_predictions.load_current_season_team_games()

    assert results.attrs["complete_through"] == "2026-12-02"
    assert results.attrs["results_discrepancies"]["moved"] == 2
    winners = nba_predictions.extract_completed_results(results)
    assert winners["0022600336"] == str(team("ATL")["id"])
    assert winners["0022600339"] == str(team("SAS")["id"])
    assert "0022600337" not in winners  # still to be played
    assert len(winners) == 12  # 11 new finals + the snapshot game
    assert not results.duplicated(["GAME_ID", "TEAM_ID"]).any()


def test_loader_snapshot_rows_are_never_altered_or_dropped(
    monkeypatch, tmp_path
):
    write_loader_files(tmp_path, "2026-11-30", dec2_schedule())
    patch_loader(monkeypatch, tmp_path, date(2026, 12, 3), dec2_boards())

    results = nba_predictions.load_current_season_team_games()

    original = results[results["GAME_ID"].astype(str).str.zfill(10) == "0022600001"]
    assert len(original) == 2
    assert pd.to_datetime(original["GAME_DATE"]).dt.date.eq(
        date(2026, 11, 30)).all()


# --- why "confirmed through" stops where it does; pending never blocks others ----

def finals_dec3_boards():
    boards = dec2_boards()
    boards[date(2026, 12, 3)] = board(
        event("UTA", "HOU", 99, 97), event("GSW", "POR", 0, 0, status="STATUS_IN_PROGRESS"))
    return boards


def test_unfinished_games_stay_pending_and_never_block_finished_ones(
    monkeypatch, tmp_path
):
    write_loader_files(tmp_path, "2026-11-30", dec2_schedule())
    patch_loader(monkeypatch, tmp_path, date(2026, 12, 3), finals_dec3_boards())

    results = nba_predictions.load_current_season_team_games()
    winners = nba_predictions.extract_completed_results(results)

    assert winners["0022600337"] == str(team("UTA")["id"])   # final Dec 3 game
    assert "0022600338" not in winners                       # GSW/POR still on
    assert winners["0022600336"] == str(team("ATL")["id"])   # moved Dec 2 game
    assert results.attrs["complete_through"] == "2026-12-02"
    waiting = results.attrs["results_pending"]
    assert [(w["game_id"], w["game"]) for w in waiting] == [("0022600338", "POR @ GSW")]


def test_a_postponed_game_does_not_hold_back_the_confirmed_date_or_other_results():
    boards = dec2_boards()
    boards[date(2026, 12, 2)] = board(
        *[e for i, e in enumerate(boards[date(2026, 12, 2)]["events"]) if i != 0],
        event("BOS", "CHA", 0, 0, status="STATUS_POSTPONED"),  # replaces its final
    )

    out = reconcile(dec2_schedule(), boards)

    assert "0022600329" not in set(out.rows["GAME_ID"])
    assert [e["game_id"] for e in out.excused] == ["0022600329"]
    assert all(u["game_id"] != "0022600329" for u in out.unresolved)
    assert out.complete_through == date(2026, 12, 2)
    assert len(set(out.rows["GAME_ID"])) == 10  # every other Dec 2 game recorded


def test_a_failed_day_is_named_in_the_warning_and_does_not_discard_later_results(
    monkeypatch, tmp_path
):
    sched = scheduled(("0022600320", "2026-12-01", "MIA", "CHI"),
                      *DEC2_GAMES)
    boards = finals_dec3_boards()
    boards[date(2026, 12, 1)] = board(event("MIA", "CHI", 100, 90))
    boards[date(2026, 12, 2)] = espn_results.EspnUnavailable("Timeout")
    write_loader_files(tmp_path, "2026-11-30", sched)
    patch_loader(monkeypatch, tmp_path, date(2026, 12, 4), boards)

    results = nba_predictions.load_current_season_team_games()

    assert results.attrs["complete_through"] == "2026-12-01"
    assert results.attrs["results_days_failed"] == ["2026-12-02"]
    assert "ESPN could not be reached for Dec 2" in results.attrs["warning"]
    assert "confirmed only through Dec 1, 2026" in results.attrs["warning"]
    winners = nba_predictions.extract_completed_results(results)
    assert winners["0022600320"] == str(team("MIA")["id"])   # before the gap
    assert winners["0022600337"] == str(team("UTA")["id"])   # after the gap


def test_a_game_that_is_not_final_is_named_in_the_stale_warning(
    monkeypatch, tmp_path
):
    write_loader_files(tmp_path, "2026-11-30", dec2_schedule())
    patch_loader(monkeypatch, tmp_path, date(2026, 12, 5), dec2_boards())

    warning = nba_predictions.load_current_season_team_games().attrs["warning"]

    assert "confirmed only through Dec 2, 2026" in warning
    assert "waiting on 2 game(s)" in warning
    assert "(not final yet)" in warning


def test_the_outcome_labels_unresolved_games_for_people():
    out = reconcile()

    assert {u["game"] for u in out.unresolved} == {"HOU @ UTA", "POR @ GSW"}
    assert "Dec 3 HOU @ UTA (not final yet)" in out.gap_detail()
