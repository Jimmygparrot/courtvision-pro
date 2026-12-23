"""Coverage invariants and future-only, synthetic publication through migration 07."""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import psycopg

import automatic_predictions as worker
import player_box_scores as boxes
import reconciliation
import verified_player_stats as players
from reviewed_finals import DELAYED_FINALS, reviewed_delay
from test_automatic_predictions import server, owner, game, live, roster
from test_phase_5b import receipt, no_events
from test_verified_player_stats import role_connection, provider_box, TATUM, BOS


@pytest.mark.parametrize("key", list(DELAYED_FINALS))
def test_delay_only_for_exact_reviewed_finals(key):
    nba_id, event_id, home, away = key
    scheduled, listed, started, h, a = DELAYED_FINALS[key]
    stamp = datetime.fromisoformat(scheduled)
    event = dict(id=event_id, key=(home, away), start_utc=datetime.fromisoformat(listed),
                 final=True, status="STATUS_FINAL", home={"score": h}, away={"score": a})
    args = [nba_id, stamp, home, away, "final", h, a, event]
    assert reviewed_delay(*args)
    for index, bad in enumerate(["0022609999", stamp+timedelta(seconds=1), away, home, "scheduled", h+1, a+1]):
        changed = args.copy()
        changed[index] = bad
        assert not reviewed_delay(*changed)
    for change in (dict(id="other"), dict(final=False), dict(home={"score": 0}),
                   dict(start_utc=event["start_utc"]+timedelta(seconds=1)), dict(status="STATUS_SCHEDULED")):
        assert not reviewed_delay(*args[:-1], {**event, **change})


def test_zero_clock_requires_exact_identity_and_zero_stats():
    g = dict(game_id="0022600309", home_team_id="1610612757", away_team_id="1610612740",
             home_score=112, away_score=109)
    payload = dict(gameTimeUTC="2026-11-29T23:00:00Z", period=4)
    stats = dict.fromkeys(boxes.STAT_KEYS.values(), 0)
    stats["minutes"] = "0:00"
    p = dict(personId=201599, statistics=stats, comment="")
    assert boxes.official_line(g, payload, p, g["away_team_id"])["disposition"] == "zero_duration"
    for change in (dict(personId=201598), dict(statistics={**stats, "points": 1}),
                   dict(statistics={"minutes": "0:00"})):
        with pytest.raises(boxes.BoxScoreError):
            boxes.official_line(g, payload, {**p, **change}, g["away_team_id"])
    with pytest.raises(boxes.BoxScoreError):
        boxes.official_line({**g, "game_id": "0022600310"}, payload, p, g["away_team_id"])


def test_integrated_forward_cycle(owner, server, monkeypatch):
    # The isolated fixture clock advances only forward. All games and rosters here are synthetic.
    for path in sorted((Path(__file__).parent / "supabase").glob("0[67]_*.sql")):
        sql = path.read_text(encoding="utf8").replace("clock_timestamp()", "public.cv_test_clock()")
        owner.execute(sql.replace("now()", "public.cv_test_clock()"))
    now = datetime(2026, 12, 29, 17, tzinfo=timezone.utc)
    day = now.date()
    prior = day - timedelta(days=1)
    owner.execute("UPDATE cv_test_time SET stamp=%s", (now,))
    owner.execute("UPDATE nba_reconciliation_config SET coverage_start=%s,enforce_canonical=true", (prior,))
    owner.execute("UPDATE nba_player_stats_config SET coverage_start=%s,active=true", (prior,))
    owner.execute("UPDATE nba_prediction_config SET active=true")
    past = game("0022609901", now - timedelta(days=1))
    target = game("0022609902", now + timedelta(hours=5))

    def final(row):
        raw = live(row, 3)
        for side in ("home", "away"):
            raw[side+"Team"]["score"] = row[side+"_score"]
        return raw

    with role_connection(server, "courtvision_ingest") as ing:
        receipt(ing, prior, now, final(past))
        receipt(ing, day, now, live(target))
    with role_connection(server, "courtvision_reconcile") as rec:
        reconciliation.run(rec, True, prior, now, fetch=no_events)
    with role_connection(server, "courtvision_player_ingest") as ing:
        data = provider_box(past, {"away": (TATUM, 27, 6, 6)})
        data["gameTimeUTC"] = past["tipoff_utc"].isoformat()
        result = players.run(ing, "2026-27", [TATUM, 9999999], True, now=now, today=day,
                             fetch=lambda _: (data, "fixture"))
        assert result["coverage"]["players_ready"] == 11
    # Verified absence is meaningful on the dashboard but cannot support a prediction.
    assert owner.execute("SELECT ready FROM nba_player_coverage WHERE player_id=9999999").fetchone()["ready"]
    with role_connection(server, "courtvision_predict") as pred:
        assert worker.player_input(pred, target, 9999999, BOS, "No sample", now, "test") is None
    with pytest.raises(psycopg.errors.CheckViolation):
        owner.execute("UPDATE nba_player_game_lines SET disposition='zero_duration',seconds=0,"
                      "stats='{}',reason='unverified' WHERE player_id=%s", (TATUM,))
    with monkeypatch.context() as scoped:
        scoped.setattr(players, "zero_duration_days", lambda *args: {TATUM: prior})
        with role_connection(server, "courtvision_player_ingest") as ing:
            held = players.publish_coverage(ing, "2026-27", prior, day, now, [TATUM])
            assert held["players_ready"] == 9
        with role_connection(server, "courtvision_predict") as pred:
            assert not players.read_sample(pred, TATUM, "2026-27", now, pregame=True).attrs["coverage_verified"]
            assert players.read_sample(pred, 101, "2026-27", now, pregame=True).attrs["coverage_verified"]
    with role_connection(server, "courtvision_player_ingest") as ing:
        assert players.publish_coverage(ing, "2026-27", prior, day, now, [TATUM])["players_ready"] == 10
    owner.execute("UPDATE nba_reconciliation_days SET issues=1 WHERE game_date=%s", (prior,))
    with role_connection(server, "courtvision_predict") as pred:
        assert worker.team_inputs(pred, day, now)[0] is None
        assert not players.read_sample(pred, TATUM, "2026-27", now, pregame=True).attrs["coverage_verified"]
    with role_connection(server, "courtvision_reconcile") as rec:
        reconciliation.run(rec, True, prior, now, fetch=no_events)
    with role_connection(server, "courtvision_predict") as pred:
        def run(apply):
            return worker.run(pred, apply, code_version="synthetic-forward-test", roster_fetch=roster,
                              game_fetch=lambda item: (live(item), "fixture"))
        key = target["game_id"]
        assert run(False)["games"][key]["winner"] == "would_publish"
        assert run(True)["games"][key]["players_written"] == 1
        assert run(True)["games"][key]["winner"] == "already_exists"
    saved = owner.execute("SELECT * FROM predictions").fetchall()
    assert len(saved) == 1 and saved[0]["created_at"] == now < saved[0]["tipoff_utc"]
    assert owner.execute("SELECT count(*) AS n FROM nba_player_predictions").fetchone()["n"] == 1
    later = target["tipoff_utc"] + timedelta(hours=3)
    owner.execute("UPDATE cv_test_time SET stamp=%s", (later,))
    with role_connection(server, "courtvision_ingest") as ing:
        receipt(ing, day, later, final(target))
    with role_connection(server, "courtvision_reconcile") as rec:
        result = reconciliation.run(rec, True, day, later, fetch=no_events)
        assert result["settled"] == 1 and not result["pending_remaining"]
        assert not reconciliation.run(rec, True, day, later, fetch=no_events)["settled"]
    saved = owner.execute("SELECT * FROM predictions").fetchone()
    assert saved["actual_winner"] == BOS and saved["completed_at"] >= target["tipoff_utc"]
