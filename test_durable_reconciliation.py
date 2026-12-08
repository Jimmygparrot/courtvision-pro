"""Exercise the real migration and worker against a private PostgreSQL cluster."""

from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import psycopg
from psycopg.rows import dict_row
import pytest

import canonical_schedule
import db
import espn_results
import freshness
import reconciliation
from scripts import settle_predictions

ROOT = Path(__file__).resolve().parent
FIRST = date(2026, 12, 4)
TODAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 13, tzinfo=timezone.utc)
INCIDENT = {
    "0022601202": ("401909450", 107, 98),
    "0022601203": ("401909451", 122, 129),
    "0022601201": ("401909452", 103, 117),
    "0022601204": ("401909453", 88, 102),
}


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    server = pytest.importorskip("pgserver").get_server(
        tmp_path_factory.mktemp("durable_pg"), cleanup_mode="delete"
    )
    try:
        uri = server.get_uri()
        with psycopg.connect(uri, autocommit=True) as conn:
            for role in ("anon", "authenticated"):
                conn.execute(f"CREATE ROLE {role} NOLOGIN")
            for name in ("01_schema.sql", "02_canonical_nba_games.sql", "03_durable_reconciliation.sql"):
                conn.execute((ROOT / "supabase" / name).read_text(encoding="utf-8"))
        yield uri
    finally:
        server.cleanup()


@pytest.fixture
def postgres(pg):
    with psycopg.connect(pg, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("""
            TRUNCATE public.predictions, public.predictions_recovered,
                public.nba_reconciliation_days, public.nba_reconciliation_queue, public.nba_games
            RESTART IDENTITY
        """)
        conn.execute(
            "UPDATE public.nba_reconciliation_config SET coverage_start = %s, enforce_canonical = true",
            (FIRST,),
        )
        yield conn


def restricted(pg, role="courtvision_app"):
    conn = psycopg.connect(pg, autocommit=True, row_factory=dict_row)
    conn.execute("SET ROLE " + role)
    return conn


def records():
    frame = pd.read_csv(ROOT / "data" / "nba_schedule_2026-27.csv", dtype=str, keep_default_na=False)
    return {row["gameId"]: row for row in frame.to_dict("records") if row["gameId"] in INCIDENT}


def tipoff(row):
    return datetime.fromisoformat(row["gameDateTimeUTC"].replace("Z", "+00:00"))


def event(row, wrong_team=None):
    home_team, away_team = canonical_schedule.pairing(row)
    home_team = wrong_team or home_team
    _, home_score, away_score = INCIDENT[row["gameId"]]
    return {
        "id": row["espn_event_id"], "date": row["gameDateTimeUTC"],
        "competitions": [{
            "status": {"type": {"name": "STATUS_FINAL"}},
            "competitors": [
                {"homeAway": side, "score": score, "winner": wins,
                 "team": {"displayName": canonical_schedule.NBA_TEAMS[team]["full_name"]}}
                for side, team, score, wins in (
                    ("home", home_team, home_score, home_score > away_score),
                    ("away", away_team, away_score, away_score > home_score),
                )
            ],
        }],
    }


def scoreboard(*events):
    def fetch(day):
        return {"events": [e for e in events if espn_results._et_date(e["date"], day) == day]}
    return fetch


def add_prediction(conn, row, recovered=False, home_override=None):
    home, away = canonical_schedule.pairing(row)
    home = home_override or home
    when = tipoff(row)
    day = espn_results._et_date(row["gameDateTimeUTC"], FIRST)
    names = [canonical_schedule.NBA_TEAMS[i]["full_name"] for i in (home, away)]
    created = when - timedelta(hours=2)
    if recovered:
        recovery_id = conn.execute(
            """
            INSERT INTO public.predictions_recovered
            (game_date, home_team, away_team, predicted_winner, home_win_probability,
             away_win_probability, probability_is_rounded, created_at, created_at_displayed,
             tipoff_displayed_utc, tipoff_displayed, model_version, recovered_from)
            VALUES (%s,%s,%s,%s,0.6,0.4,true,%s,'original created',%s,'original tipoff','test','fixture')
            RETURNING recovery_id
            """, (day, *names, names[0], created, when),
        ).fetchone()["recovery_id"]
        if recovered == "verified":
            conn.execute("SELECT public.verify_recovered_game(%s,%s,%s,%s,%s)",
                         (recovery_id, row["gameId"], home, away, when))
        return str(recovery_id)
    conn.execute(
        db.INSERT_SQL, (row["gameId"], day, when, home, names[0], away, names[1],
                        names[0], 0.6, 0.4, 0.6, created, "test", "fixture"),
    )
    return row["gameId"]


def run(pg, fetch, apply=True, since=None):
    with restricted(pg, "courtvision_reconcile") as conn:
        return reconciliation.run(conn, apply, TODAY, NOW, since=since, fetch=fetch)


def count(conn, table):
    # Call sites only pass fixed test table names.
    return conn.execute(f"SELECT count(*) AS n FROM public.{table}").fetchone()["n"]


def test_four_verified_december_finals_settle_through_canonical_pipeline(postgres, pg, monkeypatch, tmp_path):
    rows = records()
    espn_only = rows["0022601203"] | {"home_score": "", "away_score": "", "gameStatus": "live"}
    payload = [espn_only if row["gameId"] == espn_only["gameId"] else row for row in rows.values()]
    with restricted(pg, "courtvision_ingest") as ingest:
        canonical_schedule.upsert_postgres(ingest, payload)
        canonical_schedule.upsert_postgres(ingest, payload)
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            ingest.execute("SELECT * FROM public.predictions")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            ingest.execute("DELETE FROM public.nba_games")
    assert count(postgres, "nba_reconciliation_queue") == 4

    for game_id, row in rows.items():
        assert row["espn_event_id"] == INCIDENT[game_id][0]
        add_prediction(postgres, row, recovered="verified" if game_id == "0022601201" else False)
    old = postgres.execute("""
        SELECT game_id, created_at, tipoff_utc, predicted_winner, home_win_probability
        FROM public.predictions ORDER BY game_id
    """).fetchall()
    assert count(postgres, "nba_prediction_backlog") == 4
    fetch = scoreboard(*(event(row) for row in rows.values()))
    preview = run(pg, fetch, apply=False)
    assert preview["prediction_counts"] == {"would_settle": 4}
    assert count(postgres, "nba_prediction_backlog") == 4
    assert count(postgres, "nba_reconciliation_days") == 0
    assert postgres.execute("SELECT count(*) AS n FROM public.nba_reconciliation_queue WHERE reconciled_at IS NOT NULL").fetchone()["n"] == 0
    with restricted(pg) as app:
        with pytest.raises(psycopg.errors.CheckViolation):
            app.execute("UPDATE public.predictions SET actual_winner = home_team_id, completed_at = now()")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app.execute("UPDATE public.nba_reconciliation_queue SET home_score=0")
    monkeypatch.setattr(db, "load_settings", lambda **_: None)
    monkeypatch.setattr(db, "connect", lambda _: restricted(pg, "courtvision_reconcile"))
    code, result = settle_predictions.run(
        True, now=NOW, today=TODAY, canonical=True, fetch=fetch, env={},
        root=tmp_path, write_status=True,
    )
    assert code == 0 and result["settled"] == 4 and result["pending_remaining"] == 0
    assert result["results_confirmed_through"] == TODAY.isoformat()
    assert result["results_through"] == "2026-12-05"
    assert result["reconciliation_counts"] == {"reconciled": 4}
    assert settle_predictions.read_status(tmp_path)["reconciliation"]["pending_remaining"] == 0
    report = freshness.build_report(tmp_path, TODAY, results_attrs={"complete_through": "2026-12-03"})
    assert report.results_confirmed_through == TODAY
    history = {
        row["game_id"]: row for row in
        postgres.execute("SELECT * FROM public.prediction_history_all").fetchall()
    }
    for game_id, row in rows.items():
        _, home, away = INCIDENT[game_id]
        expected = row["homeTeam_teamId"] if home > away else row["awayTeam_teamId"]
        assert history[game_id]["actual_winner"] == expected
    assert history["0022601201"]["source"] == "recovered"
    scored = postgres.execute("SELECT game_id, result_source FROM public.nba_reconciliation_queue").fetchall()
    assert {r["result_source"] for r in scored} == {"nba_games_page", "espn:401909451"}
    assert postgres.execute("""
        SELECT game_id, created_at, tipoff_utc, predicted_winner, home_win_probability
        FROM public.predictions ORDER BY game_id
    """).fetchall() == old
    assert run(pg, fetch)["settled"] == 0
    with restricted(pg) as app:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app.execute("SELECT public.settle_canonical_prediction('pregame_saved', '0022601202')")
    with restricted(pg, "courtvision_reconcile") as worker:
        assert worker.execute(
            "SELECT public.settle_canonical_prediction('pregame_saved', '0022601202') AS state"
        ).fetchone()["state"] == "already_settled"
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            worker.execute("UPDATE public.predictions SET actual_winner = home_team_id")


def test_earlier_gap_survives_a_newer_settlement_and_provider_outage(postgres, pg):
    rows = records()
    earlier, newer = rows["0022601202"], rows["0022601204"]
    open_earlier = earlier | {"gameStatus": "scheduled", "home_score": "", "away_score": ""}
    canonical_schedule.upsert_postgres(postgres, [open_earlier, newer])
    add_prediction(postgres, earlier)
    add_prediction(postgres, newer)
    first = run(pg, scoreboard(event(newer)))
    assert first["settled"] == 1 and first["pending_remaining"] == 1
    assert first["results_through"] == "2026-12-05"
    assert first["results_confirmed_through"] is None
    assert first["pending_overdue"] == 1 and first["incomplete"]

    def outage(_):
        raise espn_results.EspnUnavailable("fixture outage")

    offline = run(pg, outage)
    assert offline["days_unavailable"]
    assert offline["prediction_counts"] == {"awaiting_final": 1}
    assert offline["incomplete"]
    assert postgres.execute(
        "SELECT last_state FROM public.nba_reconciliation_queue WHERE game_id=%s",
        (earlier["gameId"],),
    ).fetchone()["last_state"] == "awaiting_final"
    resumed = run(pg, scoreboard(event(earlier), event(newer)))
    assert resumed["settled"] == 1 and resumed["pending_remaining"] == 0
    assert resumed["results_confirmed_through"] == TODAY.isoformat()


def test_rejected_and_zero_row_updates_are_both_retryable(postgres, pg):
    rows = records()
    first, second, third = [rows[i] for i in ("0022601202", "0022601203", "0022601204")]
    canonical_schedule.upsert_postgres(postgres, [first, second, third])
    for row in (first, second, third):
        add_prediction(postgres, row)
    postgres.execute("""
        CREATE FUNCTION public.test_reject_update() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.game_id = '0022601202' THEN RETURN NULL; END IF;
            IF NEW.game_id = '0022601203' THEN
                RAISE EXCEPTION 'forced rejection' USING ERRCODE='23514';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER test_reject_update BEFORE UPDATE ON public.predictions
        FOR EACH ROW EXECUTE FUNCTION public.test_reject_update();
    """)
    try:
        r = run(pg, scoreboard(event(first), event(second), event(third)))
        assert r["prediction_counts"] == {"write_rejected": 2, "settled": 1}
        assert r["pending_remaining"] == 2 and r["pending_overdue"] == 2 and r["incomplete"]
    finally:
        postgres.execute("DROP TRIGGER test_reject_update ON public.predictions")
        postgres.execute("DROP FUNCTION public.test_reject_update()")
    assert run(pg, scoreboard(event(first), event(second), event(third)))["settled"] == 2


def test_mapping_conflict_cancellation_postponement_and_unverified_recovery(postgres, pg, monkeypatch):
    rows = records()
    bad, canceled, postponed, unknown = [rows[i] for i in INCIDENT]
    canonical_schedule.upsert_postgres(postgres, [
        bad, canceled | {"gameStatus": "canceled", "home_score": "", "away_score": ""},
        postponed | {"gameStatus": "postponed", "home_score": "", "away_score": ""}, unknown,
    ])
    for row in (bad, canceled, postponed):
        add_prediction(postgres, row)
    add_prediction(postgres, unknown, recovered="unverified")
    result = run(pg, scoreboard(event(bad, wrong_team="1610612738"), event(unknown)))
    assert result["prediction_counts"] == {
        "mapping_mismatch": 1, "canceled": 1, "postponed": 1, "unverified_recovered": 1,
    }
    assert result["pending"] == 4 and result["pending_remaining"] == 3
    assert result["pending_overdue"] == 2 and result["incomplete"]
    monkeypatch.setattr(db, "connect", lambda: restricted(pg))
    dashboard_pending = db.read_pending(settleable_only=False)
    assert len(dashboard_pending) == 3
    assert freshness.summarize_pending(dashboard_pending, TODAY)[2] == 2

    def outage(_):
        raise espn_results.EspnUnavailable("fixture outage")

    assert run(pg, outage)["prediction_counts"]["mapping_mismatch"] == 1
    recovered = run(pg, scoreboard(event(bad), event(unknown)))
    assert recovered["settled"] == 1 and recovered["pending_remaining"] == 2


def test_prediction_team_mismatch_never_grades_even_with_a_canonical_final(postgres, pg):
    row = records()["0022601202"]
    canonical_schedule.upsert_postgres(postgres, [row])
    add_prediction(postgres, row, home_override="1610612738")
    result = run(pg, scoreboard(event(row)))
    assert result["prediction_counts"] == {"team_mismatch": 1}
    assert result["pending_remaining"] == 1 and result["incomplete"]
    assert result["results_confirmed_through"] == TODAY.isoformat()


def test_late_official_game_reopens_a_verified_day(postgres, pg):
    rows = records()
    earlier, newer = rows["0022601202"], rows["0022601204"]
    canonical_schedule.upsert_postgres(postgres, [newer])
    assert run(pg, scoreboard(event(newer)))["results_confirmed_through"] == TODAY.isoformat()
    canonical_schedule.upsert_postgres(
        postgres, [earlier | {"gameStatus": "scheduled", "home_score": "", "away_score": ""}]
    )
    add_prediction(postgres, earlier)
    replay = run(pg, scoreboard(event(newer)))
    assert replay["results_confirmed_through"] is None
    assert replay["prediction_counts"] == {"awaiting_final": 1}
    assert replay["reconciliation_queue_unresolved"] == 1
    assert run(pg, scoreboard(event(earlier), event(newer)))["settled"] == 1


def test_cutover_requires_owner_activation_and_since_does_not_hide_overdue_rows(postgres, pg, monkeypatch):
    monkeypatch.setattr(db, "connect", lambda: restricted(pg))
    assert db.canonical_settlement_active()
    rows = records()
    earlier, newer = rows["0022601202"], rows["0022601204"]
    canonical_schedule.upsert_postgres(postgres, [earlier, newer])
    add_prediction(postgres, earlier)
    add_prediction(postgres, newer)
    fetch = scoreboard(event(earlier), event(newer))
    postgres.execute("UPDATE public.nba_reconciliation_config SET enforce_canonical = false")
    assert not db.canonical_settlement_active()
    assert run(pg, fetch, apply=False)["prediction_counts"] == {"would_settle": 2}
    with pytest.raises(ValueError, match="inactive"):
        run(pg, fetch)
    postgres.execute("UPDATE public.nba_reconciliation_config SET enforce_canonical = true")
    assert settle_predictions.main([]) == settle_predictions.EXIT_ERROR
    scoped = run(pg, fetch, since="2026-12-05")
    assert scoped["prediction_counts"] == {"outside_scope": 1, "settled": 1}
    assert scoped["incomplete"] and scoped["pending_remaining"] == 1


def test_missing_earlier_calendar_day_is_not_inferred_from_newer_finals():
    games = {"newer": {"game_date": FIRST + timedelta(days=1), "winner": "1", "status": "final"}}
    checked = {FIRST + timedelta(days=1): {"issues": 0, "attempted_at": NOW}}
    assert reconciliation.confirmed_through(FIRST, TODAY, checked, games) == FIRST - timedelta(days=1)
    planned = reconciliation.select_days(FIRST, TODAY, checked, games)
    assert FIRST in planned
