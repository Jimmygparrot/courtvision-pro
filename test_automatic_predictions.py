"""Isolated pregame publication, model provenance, and clock-boundary tests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pandas as pd
import psycopg
from psycopg.rows import dict_row
import pytest
import requests

import automatic_predictions as worker
import canonical_schedule
import nba_predictions as nba
import player_projection
import reconciliation
import verified_player_stats
from test_verified_player_stats import BOS, DET, TATUM, identity, official, provider_box, role_connection

NOW = datetime(2026, 12, 7, 17, tzinfo=timezone.utc)
TIPOFF = NOW + timedelta(hours=5)
DAY = date(2026, 12, 7)
PRIOR = "0022601201"
TARGET = "0022601208"
CODE = "fixture-release-sha"


@pytest.fixture(scope="module")
def server(tmp_path_factory):
    pg = pytest.importorskip("pgserver").get_server(
        tmp_path_factory.mktemp("auto_pg"), cleanup_mode="delete"
    )
    try:
        uri = pg.get_uri()
        with psycopg.connect(uri, autocommit=True) as owner:
            owner.execute("CREATE ROLE anon NOLOGIN")
            owner.execute("CREATE ROLE authenticated NOLOGIN")
            owner.execute("CREATE TABLE public.cv_test_time (stamp timestamptz NOT NULL)")
            owner.execute("INSERT INTO public.cv_test_time VALUES (%s)", (NOW,))
            owner.execute("""
                CREATE FUNCTION public.cv_test_clock() RETURNS timestamptz
                LANGUAGE SQL VOLATILE SECURITY DEFINER SET search_path=pg_catalog,public AS
                'SELECT stamp FROM public.cv_test_time'
            """)
            for path in sorted((Path(__file__).parent / "supabase").glob("0[12345]_*.sql")):
                # The disposable cluster alone uses a controllable clock.
                # Apply the same predicates, grants, triggers and transactions.
                sql = path.read_text(encoding="utf-8").replace("clock_timestamp()", "public.cv_test_clock()")
                owner.execute(sql.replace("now()", "public.cv_test_clock()"))
        yield uri
    finally:
        pg.cleanup()


@pytest.fixture
def owner(server, monkeypatch):
    with psycopg.connect(server, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("""
          TRUNCATE public.nba_prediction_attempts, public.nba_prediction_inputs,
                   public.nba_player_predictions, public.nba_prediction_runs,
                   public.predictions, public.predictions_recovered,
                   public.nba_player_game_lines, public.nba_player_boxes, public.nba_player_coverage,
                   public.nba_reconciliation_queue, public.nba_reconciliation_days, public.nba_games
        """)
        conn.execute("UPDATE public.cv_test_time SET stamp=%s", (NOW,))
        conn.execute("UPDATE public.nba_prediction_config SET active=true")
        conn.execute("UPDATE public.nba_player_stats_config SET active=true,coverage_start='2026-12-06'")
        conn.execute("UPDATE public.nba_reconciliation_config SET enforce_canonical=true,coverage_start='2026-12-06'")
        monkeypatch.setattr(worker, "db_now", lambda c: c.execute(
            "SELECT public.cv_test_clock() AS stamp").fetchone()["stamp"])
        yield conn


def game(game_id=TARGET, tipoff=TIPOFF):
    return {**identity(game_id), "tipoff_utc": tipoff}


def live(row, status=1):
    return {"gameId": row["game_id"], "gameStatus": status, "gameTimeUtc": row["tipoff_utc"].isoformat(),
            "homeTeam": {"teamId": row["home_team_id"]}, "awayTeam": {"teamId": row["away_team_id"]},
            "gameTimeUTC": row["tipoff_utc"].isoformat()}


def empty_espn(_):
    return {"events": []}


def seed(owner, server, with_players=True):
    past = game(PRIOR, NOW - timedelta(days=1))
    target = game()
    with role_connection(server, "courtvision_ingest") as ingest:
        canonical_schedule.upsert_postgres(ingest, [official(past), official(target, status=1)])
    with role_connection(server, "courtvision_reconcile") as reconcile:
        status = reconciliation.run(reconcile, True, DAY - timedelta(days=1), NOW, fetch=empty_espn)
        assert status["results_confirmed_through"] == "2026-12-06"
    if with_players:
        with role_connection(server, "courtvision_player_ingest") as ingester:
            status = verified_player_stats.run(
                ingester, nba.CURRENT_SEASON, [TATUM], True, now=NOW, today=DAY,
                fetch=lambda _: (provider_box(past, {"away": (TATUM, 27, 6, 6)}), "NBA fixture"),
            )
            assert not status["coverage"]["missing_boxes"]
    return target


def roster(_, _page):
    return worker.Roster({TATUM: (BOS, "Jayson Tatum")}, {BOS: "fixture roster"}, 1)


def run(server, row=None, *, apply=True, board=None, **kwargs):
    board_fetch = board or (lambda _: {TARGET: live(row or game())})
    kwargs.setdefault("game_fetch", lambda item: (live(item), "fixture game page"))
    with role_connection(server, "courtvision_predict") as conn:
        result = worker.run(conn, apply, code_version=CODE, board_fetch=board_fetch, roster_fetch=roster, **kwargs)
    assert result["state"] != "failed", result
    return result


def one(conn, query):
    return conn.execute(query).fetchone()


def test_postgres_end_to_end_ingestion_atomic_publication_and_settlement(owner, server, monkeypatch):
    target = seed(owner, server)
    preview = run(server, target, apply=False)
    assert preview["games"][TARGET]["winner"] == "would_publish"
    assert one(owner, "SELECT count(*) AS n FROM public.nba_prediction_runs")["n"] == 0
    first = run(server, target)
    assert first["state"] == "complete" and first["games"][TARGET]["winner"] == "published"
    assert first["games"][TARGET]["players_written"] == 1
    saved = one(owner, "SELECT * FROM public.predictions")
    manifest = one(owner, "SELECT manifest FROM public.nba_prediction_inputs")["manifest"]
    assert saved["created_at"] == NOW and saved["tipoff_utc"] == TIPOFF
    assert saved["model_version"] == nba.MODEL_VERSION
    assert manifest["code_version"] == CODE and manifest["coverage_through"] == "2026-12-06"
    assert manifest["version"] == verified_player_stats.digest(manifest["team_results"])
    assert [row["game_id"] for row in manifest["team_results"]] == [PRIOR]
    model = one(owner, "SELECT * FROM public.nba_player_predictions")
    inputs = pd.DataFrame({"PTS": [27], "REB": [6], "AST": [6], "MIN": [48]})
    assert [model[key] for key in ("points", "rebounds", "assists", "pra")] == [
        player_projection.project(inputs, 48)[key] for key in ("points", "rebounds", "assists", "pra")
    ]
    assert model["model_version"] == player_projection.MODEL_VERSION
    assert model["manifest"]["version"] == verified_player_stats.digest(model["manifest"]["sample"])
    assert model["manifest"]["sample"][0]["game_id"] == PRIOR
    assert model["manifest"]["roster"]["source"] == "fixture roster"
    assert run(server, target)["board_requests"] == 0
    assert one(owner, "SELECT count(*) AS n FROM public.predictions")["n"] == 1
    with role_connection(server, "courtvision_predict") as role:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            role.execute("UPDATE public.predictions SET win_probability=1")
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            role.execute("DELETE FROM public.nba_player_predictions")
    owner.execute("UPDATE public.cv_test_time SET stamp=%s", (TIPOFF + timedelta(hours=3),))
    with role_connection(server, "courtvision_ingest") as ingest:
        canonical_schedule.upsert_postgres(ingest, [official(target)])
    with role_connection(server, "courtvision_reconcile") as reconcile:
        after = reconciliation.run(reconcile, True, DAY, TIPOFF + timedelta(hours=3), fetch=empty_espn)
    assert after["settled"] == 1 and after["pending_remaining"] == 0
    assert one(owner, "SELECT actual_winner FROM public.predictions")["actual_winner"] == BOS
    assert run(server, target)["games"][TARGET]["winner"] == "already_exists"
    import db
    monkeypatch.setattr(db, "connect", lambda: role_connection(server, "courtvision_app"))
    history = db.read_history()
    assert history.loc[history["game_id"].eq(TARGET), "actual_winner"].item() == BOS


def test_postgres_missing_stale_stats_and_provider_recovery(owner, server):
    target = seed(owner, server, with_players=False)

    def offline(_):
        raise requests.ConnectionError("fixture")

    failed = run(server, target, board=offline)
    assert failed["state"] == "incomplete" and failed["games"][TARGET]["winner"] == "provider_unavailable"
    owner.execute("DELETE FROM public.nba_reconciliation_days")
    waiting = run(server, target)["games"][TARGET]
    assert waiting["winner"] == "team_coverage_incomplete" and waiting["players"] == "player_coverage_incomplete"
    seed(owner, server)
    past = game(PRIOR, NOW - timedelta(days=1))
    owner.execute("UPDATE public.nba_player_coverage SET checked_at=%s", (NOW - timedelta(hours=13),))
    stale = run(server, target)["games"][TARGET]
    assert stale["winner"] == "published" and stale["players"] == "player_coverage_incomplete"
    with role_connection(server, "courtvision_player_ingest") as ingester:
        verified_player_stats.run(
            ingester, nba.CURRENT_SEASON, [TATUM], True, now=NOW, today=DAY,
            fetch=lambda _: (provider_box(past, {"away": (TATUM, 27, 6, 6)}), "NBA fixture"),
        )
    recovered = run(server, target)
    assert recovered["games"][TARGET]["players_written"] == 1
    assert recovered["games"][TARGET]["winner"] == "already_exists"


def test_postgres_live_game_page_blocks_stale_scheduled_board(owner, server):
    target = seed(owner, server)
    report = run(server, target, game_fetch=lambda item: (live(item, status=2), "fixture game page"))
    assert report["state"] == "incomplete"
    assert report["games"][TARGET]["winner"] == "status_conflict"
    assert one(owner, "SELECT count(*) AS n FROM public.predictions")["n"] == 0
    assert one(owner, "SELECT count(*) AS n FROM public.nba_player_predictions")["n"] == 0


def test_postgres_started_during_calculation_and_legacy_app_insert_blocked(owner, server, monkeypatch):
    target = seed(owner, server)
    original = worker.winner_prediction

    def cross_tipoff(*args, **kwargs):
        row = original(*args, **kwargs)
        owner.execute("UPDATE public.cv_test_time SET stamp=%s", (TIPOFF,))
        return row

    monkeypatch.setattr(worker, "winner_prediction", cross_tipoff)
    report = run(server, target)["games"][TARGET]
    assert report["winner"] == "not_pregame" and report["players"] == "tipoff_passed"
    assert one(owner, "SELECT count(*) AS n FROM public.predictions")["n"] == 0
    assert one(owner, "SELECT count(*) AS n FROM public.nba_player_predictions")["n"] == 0


def test_postgres_reschedule_mismatch_and_concurrent_workers(owner, server):
    target = seed(owner, server)
    canonical_schedule.upsert_postgres(owner, [official(target, status=1) | {"gameStatus":"postponed"}])
    assert run(server, target)["games"][TARGET]["winner"] == "postponed"
    moved = game(tipoff=TIPOFF + timedelta(minutes=30))
    canonical_schedule.upsert_postgres(owner, [official(moved, status=1)])
    assert run(server, target)["games"][TARGET]["winner"] == "schedule_changed"
    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = list(pool.map(lambda _: run(server, moved), range(2)))
    assert sorted(r["games"][TARGET]["winner"] for r in outcomes) == ["already_exists", "published"]
    assert one(owner, "SELECT count(*) AS n FROM public.nba_player_predictions")["n"] == 1
    assert one(owner, "SELECT tipoff_utc FROM public.predictions")["tipoff_utc"] == moved["tipoff_utc"]


def test_official_roster_falls_back_to_verified_team_ids(monkeypatch):
    target = game()
    calls = []

    def fetch(_):
        return {**live(target), "homeTeam": {"teamId": DET, "inactives": [{"personId": 12}]},
                "awayTeam": {"teamId": BOS, "players": [{"personId": TATUM, "name": "Jayson Tatum"}]}}, "NBA"

    def team(team_id):
        calls.append(team_id)
        return [{"personId": 12, "name": "Inactive"}, {"personId": 13, "name": "Active"}]

    monkeypatch.setattr(worker.player_box_scores, "fetch_box", fetch)
    monkeypatch.setattr(worker, "team_roster", team)
    cache = {}
    roster = worker.official_roster(target, cache)
    assert roster.players == {13: (DET, "Active"), TATUM: (BOS, "Jayson Tatum")}
    assert roster.requests == 2 and roster.sources[DET] == "NBA.com team roster"
    assert worker.official_roster(target, cache).requests == 1 and calls == [DET]


def test_postgres_same_day_results_never_enter_the_inputs(owner, server):
    target = seed(owner, server, with_players=False)
    same_day = game("0022601210", NOW - timedelta(hours=3))
    canonical_schedule.upsert_postgres(owner, [official(same_day)])
    with role_connection(server, "courtvision_reconcile") as conn:
        reconciliation.run(conn, True, DAY, NOW, fetch=empty_espn)
    report = run(server, target)
    assert report["games"][TARGET]["winner"] == "published"
    manifest = one(owner, "SELECT manifest FROM public.nba_prediction_inputs")["manifest"]
    assert [r["game_id"] for r in manifest["team_results"]] == [PRIOR]


def test_postgres_unmodified_migration_and_real_clock_guard(server):
    from urllib.parse import urlsplit, urlunsplit

    with psycopg.connect(server, autocommit=True) as owner:
        owner.execute("CREATE DATABASE phase4_real_clock")
    url = urlsplit(server)
    uri = urlunsplit(url._replace(path="/phase4_real_clock"))
    with psycopg.connect(uri, autocommit=True, row_factory=dict_row) as owner:
        for path in sorted((Path(__file__).parent / "supabase").glob("0[12345]_*.sql")):
            owner.execute(path.read_text(encoding="utf-8"))
        owner.execute("UPDATE public.nba_prediction_config SET active=true")
        actual = one(owner, "SELECT clock_timestamp() AS now")["now"]
        past = game(tipoff=actual - timedelta(minutes=1))
        canonical_schedule.upsert_postgres(owner, [official(past, status=1)])
        assert worker.publish(owner, "00000000-0000-0000-0000-000000000000", {
            "game_id": TARGET, "tipoff_utc": past["tipoff_utc"], "home_team_id": DET, "away_team_id": BOS,
        }, DAY, actual, None, [])["state"] == "not_pregame"
        with role_connection(uri, "courtvision_app") as app:
            with pytest.raises(psycopg.errors.CheckViolation, match="scheduled worker"):
                app.execute(
                    """
                    INSERT INTO public.predictions (game_id,game_date,tipoff_utc,home_team_id,
                       home_team,away_team_id,away_team,predicted_winner,home_win_probability,
                       away_win_probability,win_probability,created_at,model_version,rating_source)
                    VALUES (%s,%s,%s,%s,'Detroit Pistons',%s,'Boston Celtics','Detroit Pistons',
                            .6,.4,.6,%s,'fixture','fixture')
                    """, (TARGET, DAY, actual + timedelta(hours=1), DET, BOS, actual),
                )
