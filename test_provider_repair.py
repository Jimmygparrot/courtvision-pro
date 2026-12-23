from datetime import date, timedelta
from uuid import uuid4

import pandas as pd
import pytest
import requests

import automatic_predictions as predictions
import canonical_schedule as canonical
import reconciliation
import sdv_boxes
import slate_ingestion as slate
from schedule_refresh import refresh_canonical_schedule
from test_canonical_schedule import HOME, AWAY, NEW, event, espn_fetch, game, page
from test_phase_5b import pg, owner, role_connection

DAY = date(2026, 12, 4)


def denied(_):
    raise requests.HTTPError("403 Forbidden")


def saved():
    return {NEW: canonical.official_game(game(), "nba_schedule")}


def test_cdn_403_uses_only_verified_schedule(tmp_path):
    path = tmp_path / "schedule.csv"
    pd.DataFrame(saved().values()).to_csv(path, index=False)
    report = refresh_canonical_schedule(path, DAY, True, "2026-27", fetch=espn_fetch(event()),
                                        nba_fetch=denied, page_fetch=denied)
    assert report["mapped"] == [NEW] and report["provider_warnings"]
    assert slate.read_day(DAY, denied, espn_fetch(event()), {})[0] is None


def test_empty_feeds_cannot_erase_verified_inventory():
    assert slate.read_day(DAY, page, espn_fetch(), saved()) == (None, "no_game_date_disputed")


def test_duplicate_and_ambiguous_quarantine_and_recovery():
    duplicate = espn_fetch(event(), event())
    assert slate.read_day(DAY, denied, duplicate, saved())[0] is None
    assert reconciliation.read_scoreboard(DAY, duplicate)[0] == {}
    two = saved()
    two["0022600391"] = canonical.official_game(game("0022600391"), "nba_schedule")
    assert slate.read_day(DAY, denied, espn_fetch(event()), two)[0] is None
    assert slate.read_day(DAY, denied, espn_fetch(event()), saved())[1] == "verified_espn_slate"


def test_conflicting_score_or_time_cannot_overwrite():
    rows = saved()
    rows[NEW].update(gameStatus="final", home_score=112, away_score=101)
    assert slate.read_day(DAY, denied, espn_fetch(event(final=True)), rows)[0] is None
    moved = event(when="2026-12-05T00:40:00Z")
    assert slate.read_day(DAY, denied, espn_fetch(moved), saved())[0] is None


def test_delayed_sdv_then_complete_rotation():
    g = dict(game_id=NEW, home_team_id=HOME, away_team_id=AWAY, game_date=DAY,
             home_score=110, away_score=100, disputed=False)
    with pytest.raises(ValueError):
        sdv_boxes.rotation(g, {})
    rows = []
    for i in range(10):
        home = i < 5
        row = dict.fromkeys(sdv_boxes.STAT_KEYS, 0)
        row.update(Game_ID=NEW, Player_ID=i+1, MATCHUP="ATL vs. PHI" if home else "PHI @ ATL",
                   WL="W" if home else "L", _date=pd.Timestamp(DAY), MIN=48,
                   PTS=22 if home else 20, FGM=11 if home else 10, PLUS_MINUS=10 if home else -10)
        rows.append(row)
    assert len(sdv_boxes.rotation(g, {NEW: rows})[0]) == 10
    with pytest.raises(ValueError):
        sdv_boxes.rotation(g, {NEW: rows + rows[:1]})


def test_postgres_espn_receipt_team_only_and_replay(owner, pg, monkeypatch):
    now = predictions.db_now(owner)
    tip = (now + timedelta(hours=3)).replace(microsecond=0)
    day = tip.astimezone(slate.EASTERN).date()
    # Use only this test's identity, regardless of the date on the runner.
    raw = game(when=tip.isoformat())
    with role_connection(pg, "courtvision_ingest") as ingest:
        canonical.upsert_postgres(ingest, [canonical.official_game(raw, "nba_schedule")])
        inventory = slate.verified_inventory(ingest, day, day)
        receipt, reason = slate.read_day(day, denied, espn_fetch(event(when=tip.isoformat())),
                                         {NEW: inventory[day][NEW]})
        assert reason == "verified_espn_slate"
        slate.note_day(ingest, day, now, receipt, reason)
    owner.execute("UPDATE public.nba_prediction_config SET active=true")
    owner.execute("UPDATE public.nba_player_stats_config SET active=false")
    run_id = uuid4()
    monkeypatch.setattr(predictions, "winner_prediction", lambda *a: dict(
        home_team="Atlanta Hawks", away_team="Philadelphia 76ers", predicted_winner="Atlanta Hawks",
        home_win_probability=.6, away_win_probability=.4, win_probability=.6,
        model_version="test", rating_source="test", manifest={"test": True}))
    with role_connection(pg, "courtvision_predict") as pred:
        pred.execute("INSERT INTO public.nba_prediction_runs(run_id) VALUES (%s)", (run_id,))
        row = pred.execute("SELECT * FROM public.nba_games WHERE game_id=%s", (NEW,)).fetchone()
        board = pred.execute(slate.READY_SQL, (day,)).fetchone()["board"]
        def attempt(at):
            return predictions.attempt(pred, row, run_id, day, board, now, at, True, "test",
                                       [], None, denied, denied, None, (False, set(), False))
        first = attempt(now)
        assert first["winner"] == "published" and first["players"] == "player_backend_inactive"
        assert attempt(now)["winner"] == "already_exists"
        assert attempt(tip)["winner"] == "missed_tipoff"
    assert owner.execute("SELECT count(*) n FROM public.predictions WHERE game_id=%s",
                         (NEW,)).fetchone()["n"] == 1


def test_postgres_final_after_provider_recovery(owner, pg):
    now = predictions.db_now(owner)
    tip = (now - timedelta(days=2)).replace(microsecond=0)
    day = tip.astimezone(slate.EASTERN).date()
    key = "0022600399"
    raw = game(key, tip.isoformat())
    provider = espn_fetch(event("401000099", tip.isoformat(), final=True))
    with role_connection(pg, "courtvision_ingest") as ingest:
        rows = {key: canonical.official_game(raw, "nba_schedule")}
        assert slate.read_day(day, denied, denied, rows)[0] is None
        receipt, reason = slate.read_day(day, denied, provider, rows)
        assert reason == "verified_espn_slate"
        slate.note_day(ingest, day, now, receipt, reason)
    with role_connection(pg, "courtvision_reconcile") as recon:
        matched = reconciliation.read_games(recon)[key]
        states, _ = reconciliation.on_day(recon, day, [matched], {}, True, now,
                                          reconciliation.read_scoreboard(day, provider))
        assert states[key] == "reconciled"
        final = reconciliation.read_games(recon)[key]
        assert final["winner"] == HOME and final["result_source"] == "espn:401000099"
        assert (final["final_home_score"], final["final_away_score"]) == (110, 101)


def test_sdv_download_rejects_duplicate_and_preserves_other_game(monkeypatch):
    raw = pd.DataFrame([dict(season_id=22026, player_id=1, game_id=key,
                             game_date="2026-12-04", matchup="ATL vs. PHI", wl="W",
                             min=30, video_available=1,
                             **{k.lower(): 0 for k in sdv_boxes.STAT_KEYS})
                        for key in (NEW, NEW, "0022600391")])
    monkeypatch.setattr(sdv_boxes, "download_source", lambda *a, **kw: None)
    monkeypatch.setattr(sdv_boxes, "read_source_file", lambda path: raw)
    assert set(sdv_boxes.load("2026-27", DAY)) == {"0022600391"}


def test_failed_player_download_does_not_block_team_stage(monkeypatch):
    from contextlib import nullcontext
    from scripts import run_coordinated_workers as cycle

    monkeypatch.setattr(cycle.worker_safety, "read_only", lambda conn: None)
    monkeypatch.setattr(cycle.predictions, "db_now", lambda conn: pd.Timestamp("2026-12-04T17:00Z"))
    monkeypatch.setattr(cycle.slate_ingestion, "backfill", lambda *a, **kw: {"unverified_days": 0})
    monkeypatch.setattr(cycle.reconciliation, "run", lambda *a, **kw: dict(
        incomplete=False, results_confirmed_through="2026-12-03",
        results_through="2026-12-03", stuck=0, settled=1))

    def delayed(*args, **kwargs):
        raise requests.Timeout()

    monkeypatch.setattr(cycle.players, "run", delayed)
    monkeypatch.setattr(cycle.predictions, "run", lambda *a, **kw: dict(
        state="complete", slate_ready=True, run_id="fixture"))
    stages = {}
    cycle.run_stages(None, lambda stage: nullcontext(), dict.fromkeys(cycle.VARIABLES, True),
                     False, "fixture", None, stages)
    assert stages["players"]["error"] == "Timeout"
    assert stages["prediction"]["state"] == "complete"
    assert stages["settlement"]["settled"] == 1
