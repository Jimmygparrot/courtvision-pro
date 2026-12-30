"""Phase 5 release findings exercised with local PostgreSQL and dated source fixtures."""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
from threading import Event
from uuid import uuid4
from urllib.parse import urlsplit, urlunsplit

import pgserver
import psycopg
from psycopg.rows import dict_row
import pytest

import automatic_predictions as worker
import canonical_schedule as canonical
import db
import espn_results
import nba_predictions
import reconciliation
from scripts import check_worker_health, run_coordinated_workers as cycle
import slate_ingestion as slate
from test_automatic_predictions import live
from test_verified_player_stats import BOS, DET, TATUM, identity, official, provider_box, role_connection
import verified_player_stats as players

ROOT = Path(__file__).parent
OPENING = date(2025, 10, 20)
DAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 17, tzinfo=timezone.utc)


def board_page(day, games=(), *, include_count=True):
    props = {"hasError": False, "selectedDate": day.isoformat(),
             "allGamesInCurrentYear": {str(day.year): {day.isoformat(): len(games)} if include_count else {}},
             "gameCardFeed": {"modules": [{"cards": [{"cardData": row} for row in games]}]}}
    return '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(
        {"props": {"pageProps": props}}
    ) + "</script>"


def no_events(_):
    return {"events": []}


def game(game_id, tipoff):
    return {**identity(game_id), "tipoff_utc": tipoff}


def receipt(conn, day, stamp, *raw_games):
    observed, reason = slate.read_day(day, lambda _: board_page(day, raw_games), no_events)
    assert observed is not None
    slate.note_day(conn, day, stamp, observed, reason)


def legacy(conn, row, *, settled=False):
    stamp = row["tipoff_utc"]
    day = stamp.astimezone(players.EASTERN).date()
    conn.execute(
        """
        INSERT INTO public.predictions (game_id,game_date,tipoff_utc,home_team_id,home_team,
            away_team_id,away_team,predicted_winner,home_win_probability,away_win_probability,
            win_probability,created_at,model_version,rating_source,actual_winner,completed_at)
        VALUES (%s,%s,%s,%s,'Detroit Pistons',%s,'Boston Celtics','Detroit Pistons',
                .6,.4,.6,%s,'test','test',%s,%s)
        """,
        (row["game_id"], day, stamp, DET, BOS, stamp-timedelta(hours=1),
         DET if settled else None, stamp+timedelta(hours=3) if settled else None),
    )


@pytest.fixture(scope="module")
def pg(tmp_path_factory):
    server = pgserver.get_server(tmp_path_factory.mktemp("phase5b_pg"), cleanup_mode="delete")
    try:
        uri = server.get_uri()
        with psycopg.connect(uri, autocommit=True, row_factory=dict_row) as owner:
            owner.execute("CREATE ROLE anon NOLOGIN")
            owner.execute("CREATE ROLE authenticated NOLOGIN")
            for path in sorted((ROOT / "supabase").glob("0[123456]_*.sql")):
                if path.name.startswith("06_"):
                    for index in range(5):
                        legacy(owner, game(f"00226008{index:02d}",
                                           datetime(2026, 11, 1+index, 23, tzinfo=timezone.utc)),
                               settled=index in {0, 4})
                owner.execute(path.read_text(encoding="utf-8"))
        yield uri
    finally:
        server.cleanup()


@pytest.fixture
def owner(pg):
    with psycopg.connect(pg, autocommit=True, row_factory=dict_row) as conn:
        yield conn


def test_postgres_exact_migrations_01_to_06_install_on_empty_database(owner, pg):
    owner.execute("CREATE DATABASE phase5b_fresh")
    parts = urlsplit(pg)
    uri = urlunsplit(parts._replace(path="/phase5b_fresh"))
    with psycopg.connect(uri, autocommit=True, row_factory=dict_row) as fresh:
        for path in sorted((ROOT / "supabase").glob("0[123456]_*.sql")):
            fresh.execute(path.read_text(encoding="utf-8"))
        assert slate.installed(fresh)
        assert fresh.execute("SELECT count(*) AS n FROM public.prediction_history_display").fetchone()["n"] == 0
        assert fresh.execute("SELECT count(*) AS n FROM public.nba_schedule_readiness").fetchone()["n"] == 0
        assert not fresh.execute("SELECT active FROM public.nba_prediction_config").fetchone()["active"]


def test_no_game_proof_requires_explicit_count_and_corroboration():
    assert slate.read_day(OPENING, lambda d: board_page(d), no_events)[1] == "confirmed_no_games"
    assert slate.read_day(OPENING, lambda d: board_page(d, include_count=False), no_events)[0] is None
    assert slate.read_day(OPENING, lambda d: board_page(d), lambda _: {})[0] is None

    def outage(_):
        raise espn_results.EspnUnavailable("fixture")

    assert slate.read_day(OPENING, lambda d: board_page(d), outage)[0] is None
    assert slate.read_day(OPENING, lambda _: "", no_events)[0] is None


def test_postgres_bootstrap_retries_without_certifying_empty_and_persists_watermark(owner, pg, monkeypatch):
    missing = OPENING + timedelta(days=1)
    final_day = missing + timedelta(days=1)
    raw = live(game("0022500001", players.boundary(final_day) + timedelta(hours=19)), 3)
    raw["homeTeam"]["score"], raw["awayTeam"]["score"] = 112, 108

    def fetch(day):
        return board_page(day, [raw] if day == final_day else (), include_count=day != missing)

    with role_connection(pg, "courtvision_ingest") as ingest:
        preview = slate.backfill(ingest, OPENING, final_day, limit=1, nba_fetch=fetch, espn_fetch=no_events)
        assert preview["verified_days"] == 0
        first = slate.backfill(ingest, OPENING, final_day, True, limit=1, nba_fetch=fetch, espn_fetch=no_events)
    assert first["verified_through"] == OPENING.isoformat()
    # Subsequent connections resume from persisted progress, including failed attempts.
    for _ in range(2):
        with role_connection(pg, "courtvision_ingest") as ingest:
            report = slate.backfill(ingest, OPENING, final_day, True, limit=1, nba_fetch=fetch, espn_fetch=no_events)
    assert report["verified_days"] == 2 and report["verified_through"] == OPENING.isoformat()
    assert owner.execute("SELECT count(*) AS n FROM public.nba_games WHERE game_id=%s", (raw["gameId"],)).fetchone()["n"] == 1
    with role_connection(pg, "courtvision_reconcile") as recon:
        recon.execute("SELECT public.note_nba_reconciliation_day(%s,0)", (missing,))
    assert not owner.execute(
        "SELECT verified_at FROM public.nba_reconciliation_days WHERE game_date=%s", (missing,)
    ).fetchone()["verified_at"]
    with role_connection(pg, "courtvision_ingest") as ingest:
        recovered = slate.backfill(ingest, OPENING, final_day, True, limit=1,
                                   nba_fetch=board_page, espn_fetch=no_events)
        replay = slate.backfill(ingest, OPENING, final_day, True, limit=1,
                                nba_fetch=board_page, espn_fetch=no_events)
    assert recovered["verified_through"] == final_day.isoformat() and recovered["unverified_days"] == 0
    assert replay["attempts"] == {}
    monkeypatch.setattr(db, "connect", lambda: role_connection(pg, "courtvision_app"))
    # The dashboard role can read a verified no-game date without accessing raw receipts.
    rows, evidence = db.read_schedule_day(OPENING)
    assert rows == [] and evidence["ready"]
    rows, evidence = db.read_schedule_day(final_day)
    assert evidence["ready"] and [row["game_id"] for row in rows] == [raw["gameId"]]


def test_postgres_no_false_green_for_stale_or_unpublished_slate(owner, pg, monkeypatch):
    day = DAY + timedelta(days=2)
    now = players.boundary(day) + timedelta(hours=12)
    stamp = now + timedelta(hours=4)
    known = game("0022600840", stamp)
    new = game("0022600841", stamp)
    finished = live(known)
    finished["gameStatusText"] = "Canceled"
    monkeypatch.setattr(worker, "db_now", lambda _: now)

    with role_connection(pg, "courtvision_ingest") as ingest:
        receipt(ingest, day, now, finished, live(new))
    # A canonical game that moves while the stored slate still lists it
    # invalidates that receipt even when every remaining known game is handled.
    owner.execute("UPDATE public.nba_games SET tipoff_utc=tipoff_utc+interval '1 day' WHERE game_id=%s",
                  (new["game_id"],))
    with role_connection(pg, "courtvision_predict") as pred:
        missing = worker.run(pred, code_version="test")
    assert missing["state"] == "incomplete" and missing["slate_ready"] is False
    assert missing["slate_problem"] == "canonical_inventory_mismatch"
    assert missing["unpublished_official_games"] == [new["game_id"]]
    with role_connection(pg, "courtvision_ingest") as ingest:
        receipt(ingest, day, now, finished)
    with role_connection(pg, "courtvision_predict") as pred:
        assert worker.run(pred, code_version="test")["state"] == "complete"
    monkeypatch.setattr(worker, "db_now", lambda _: now + timedelta(minutes=20))
    with role_connection(pg, "courtvision_predict") as pred:
        stale = worker.run(pred, code_version="test")
    assert stale["state"] == "incomplete" and stale["slate_ready"] is False


def test_postgres_rollback_preserves_clock_guard_and_removes_legacy_write_grants(owner, pg):
    now = worker.db_now(owner)
    past = game("0022600870", now - timedelta(hours=2))
    future = game("0022600871", now + timedelta(days=2))
    with role_connection(pg, "courtvision_ingest") as ingest:
        canonical.upsert_postgres(ingest, [official(past, 1), official(future, 1)])
    for active in (True, False):
        owner.execute("UPDATE public.nba_prediction_config SET active=%s", (active,))
        with pytest.raises(psycopg.errors.CheckViolation, match="canonical game"):
            legacy(owner, past)
        with role_connection(pg, "courtvision_app") as app:
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                legacy(app, future)
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute("UPDATE public.predictions SET actual_winner=%s", (DET,))
            for expression in (
                "verify_recovered_game(1,'0022600871','1610612765','1610612738',now())",
                "grade_recovered_prediction(1,'1610612765',101,100,3,'archive')",
            ):
                with pytest.raises(psycopg.errors.InsufficientPrivilege):
                    app.execute(f"SELECT public.{expression}")
    with role_connection(pg, "courtvision_predict") as pred:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            pred.execute("UPDATE public.nba_schedule_days SET state='verified'")


def test_postgres_permanent_guard_allows_the_restricted_publisher_with_fresh_evidence(owner, pg):
    now = worker.db_now(owner)
    tipoff = now + timedelta(days=5)
    day = tipoff.astimezone(players.EASTERN).date()
    target = game("0022600860", tipoff.replace(microsecond=0))
    with role_connection(pg, "courtvision_ingest") as ingest:
        receipt(ingest, day, now, live(target))
    owner.execute("UPDATE public.nba_prediction_config SET active=true")
    run_id = uuid4()
    winner = {
        "home_team": "Detroit Pistons", "away_team": "Boston Celtics",
        "predicted_winner": "Detroit Pistons", "home_win_probability": 0.6,
        "away_win_probability": 0.4, "win_probability": 0.6,
        "model_version": "release-test", "rating_source": "test",
        "manifest": {"test": True},
    }
    props = [{
        "player_id": TATUM, "team_id": BOS, "player_name": "Jayson Tatum",
        "model_version": "release-test", "projected_minutes": 35, "points": 27,
        "rebounds": 6, "assists": 6, "manifest": {"test": True},
    }]
    with role_connection(pg, "courtvision_predict") as pred:
        pred.execute("INSERT INTO public.nba_prediction_runs(run_id) VALUES (%s)", (run_id,))
        result = worker.publish(pred, run_id, target, day, now, winner, props)
        replay = worker.publish(pred, run_id, target, day, now, winner, props)
    assert result == {"state": "ok", "winner": "published", "players_written": 1}
    assert replay == {"state": "ok", "winner": "already_exists", "players_written": 0}
    assert owner.execute("SELECT created_at < tipoff_utc AS pregame FROM public.predictions "
                         "WHERE game_id=%s", (target["game_id"],)).fetchone()["pregame"]


def test_postgres_pregame_player_uses_prior_day_cutoff_despite_unrelated_box(owner, pg):
    prior_day = DAY - timedelta(days=1)
    prior = game("0022600850", players.boundary(prior_day) + timedelta(hours=12))
    other = game("0022600851", players.boundary(DAY) + timedelta(hours=8))
    owner.execute("UPDATE public.nba_reconciliation_config SET coverage_start=%s,enforce_canonical=true", (prior_day,))
    owner.execute("UPDATE public.nba_player_stats_config SET coverage_start=%s,active=true", (prior_day,))

    def raw(row):
        value = live(row, 3)
        value["homeTeam"]["score"], value["awayTeam"]["score"] = row["home_score"], row["away_score"]
        return value

    with role_connection(pg, "courtvision_ingest") as ingest:
        receipt(ingest, prior_day, NOW, raw(prior))
    with role_connection(pg, "courtvision_reconcile") as recon:
        result = reconciliation.run(recon, True, prior_day, NOW, fetch=no_events)
        assert result["results_confirmed_through"] == prior_day.isoformat()
    with role_connection(pg, "courtvision_player_ingest") as ingest:
        result = players.run(ingest, "2026-27", [TATUM], True, now=NOW, today=DAY,
                             fetch=lambda _: (provider_box(prior, {"away": (TATUM, 27, 6, 6)}), "test NBA"))
        assert result["coverage"]["players_ready"] == 10
    with role_connection(pg, "courtvision_ingest") as ingest:
        receipt(ingest, DAY, NOW, raw(other))
    with role_connection(pg, "courtvision_predict") as pred:
        assert not players.read_sample(pred, TATUM, "2026-27", NOW).attrs["coverage_verified"]
    with role_connection(pg, "courtvision_predict") as pred:
        sample = players.read_sample(pred, TATUM, "2026-27", NOW, pregame=True)
    assert sample.attrs["coverage_verified"] and sample.Game_ID.tolist() == [prior["game_id"]]
    assert sample.attrs["coverage_through"] == prior_day.isoformat()


def test_postgres_history_exposes_disposition_and_excludes_canceled_grades(owner, pg, monkeypatch):
    for i, status in enumerate(("canceled", "postponed", "final", "scheduled", "final")):
        tipoff = datetime(2026, 11, 1+i, 23, tzinfo=timezone.utc)
        if status == "scheduled":
            tipoff = worker.db_now(owner) + timedelta(days=40)
        row = official(game(f"00226008{i:02d}", tipoff), 1 if status == "scheduled" else 3)
        if status in {"canceled", "postponed"}:
            row.update(gameStatus=status, home_score="", away_score="")
        canonical.upsert_postgres(owner, [row])
    monkeypatch.setattr(db, "connect", lambda: role_connection(pg, "courtvision_app"))
    history = db.read_history().sort_values("game_id")
    cohort = history[history.game_id.str.startswith("002260080")]
    assert cohort.settlement_status.tolist() == ["canceled", "postponed", "unresolved", "pending", "settled"]
    assert nba_predictions.prediction_accuracy(history) == (1, 1.0)
    accuracy = db.read_accuracy()
    assert accuracy["completed"] == 1 and accuracy["correct"] == 1


def test_postgres_cycle_serializes_and_persists_order_and_health(owner, pg, monkeypatch):
    flags = dict(settlement=True, players=True, prediction=True)
    at_ingestion, release = Event(), Event()
    order = []

    def ingestion(*args, **kwargs):
        order.append("ingestion")
        at_ingestion.set()
        assert release.wait(25)
        return {"unverified_days": 0}

    def result(name, payload):
        order.append(name)
        return payload

    monkeypatch.setattr(cycle, "ensure_receipt", lambda *args: True)
    monkeypatch.setattr(slate, "backfill", ingestion)
    monkeypatch.setattr(reconciliation, "run", lambda *a, **k: result("settlement", {
        "incomplete": False, "results_confirmed_through": DAY.isoformat(),
        "results_through": DAY.isoformat(), "stuck": 0, "settled": 0,
    }))
    owner.execute("UPDATE public.nba_player_stats_config SET coverage_start=%s,active=true", (OPENING,))
    monkeypatch.setattr(players, "run", lambda *a, **k: result("players", {"coverage": {}, "game_outcomes": {}}))
    monkeypatch.setattr(worker, "run", lambda *a, **k: result("prediction", {"state": "incomplete", "run_id": "fixture"}))

    def launch():
        with role_connection(pg, "courtvision_ingest") as lock, role_connection(pg, "courtvision_ingest") as writer:
            return cycle.run(lock, writer, lambda name: role_connection(pg, cycle.WORKER_ROLES[name][0]),
                             flags, True, "test")

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(launch)
        try:
            assert at_ingestion.wait(25)
            competing = pool.submit(launch).result(timeout=25)
            assert competing["reason"] == "worker_already_running"
        finally:
            release.set()
        assert first.result(timeout=25)["state"] == "incomplete"
    assert order == ["ingestion", "settlement", "players", "prediction"]
    with role_connection(pg, "courtvision_app") as app:
        latest = app.execute("SELECT * FROM public.nba_worker_runs").fetchone()
        assert latest["stages"]["prediction"]["state"] == "incomplete"
        now = worker.db_now(app)
        assert check_worker_health.classify(latest, now) == "incomplete"
        assert check_worker_health.classify(latest, now + timedelta(hours=1)) == "missed_run"


def test_watchdog_flags_missing_and_stuck_runs():
    assert check_worker_health.classify(None, NOW) == "missed_run"
    assert check_worker_health.classify({"state": "running", "started_at": NOW}, NOW) == "running"
    assert check_worker_health.classify({"state": "running", "started_at": NOW},
                                        NOW + timedelta(minutes=21)) == "stuck_run"
