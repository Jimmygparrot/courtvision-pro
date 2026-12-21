"""Run database-backed NBA workers in dependency order with one shared lock."""
import argparse
from contextlib import nullcontext
from datetime import timedelta
from functools import lru_cache
import json
import os
from pathlib import Path
import sys
from uuid import uuid4

import pandas as pd
from psycopg.types.json import Jsonb

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import automatic_predictions as predictions
import db
import worker_safety
import espn_results
from nba_stats import CURRENT_SEASON, prepare_player_directory
import reconciliation
from scripts.generate_predictions import prediction_version
import slate_ingestion
import verified_player_stats as players

WORKER_ROLES = {
    "ingestion": ("courtvision_ingest", "COURTVISION_INGEST_DB_"),
    "settlement": ("courtvision_reconcile", "COURTVISION_RECONCILE_DB_"),
    "players": ("courtvision_player_ingest", "COURTVISION_PLAYER_DB_"),
    "prediction": ("courtvision_predict", "COURTVISION_PREDICT_DB_"),
}
VARIABLES = {
    "settlement": "COURTVISION_CANONICAL_SETTLEMENT",
    "players": "COURTVISION_VERIFIED_PLAYER_STATS",
    "prediction": "COURTVISION_AUTOMATIC_PREDICTIONS",
}


def connect(stage):
    role, prefix = WORKER_ROLES[stage]
    settings = db.load_settings(secrets={}, role=role, prefix=prefix)
    worker_safety.validate_target(settings)
    return db.connect(settings)


def precheck():
    """Validate core roles. Player credentials are checked within their own stage."""
    for stage, (role, _) in WORKER_ROLES.items():
        if stage == "players":
            continue
        with connect(stage) as conn:
            conn.read_only = True
            row = conn.execute(
                "SELECT current_user AS role, current_database() AS db, "
                "current_setting('transaction_read_only') AS ro"
            ).fetchone()
            if row != {"role": role, "db": "postgres", "ro": "on"} or not slate_ingestion.installed(conn):
                raise ValueError("Unexpected database, role or schema")
            if stage == "prediction":
                row = conn.execute("""
                    SELECT s.enforce_canonical AND s.coverage_start <= today
                       AND p.active AS ready
                    FROM public.nba_reconciliation_config s
                    CROSS JOIN public.nba_prediction_config p
                    CROSS JOIN (SELECT (clock_timestamp() AT TIME ZONE 'America/New_York')::date today) d
                """).fetchone()
                if not row or not row["ready"]:
                    raise ValueError("Database activation or coverage incomplete")


def recover_stale(write, open_stage):
    """Only the current cycle owner may close abandoned runs. Never touch forecasts."""
    worker_safety.check_lease()
    with open_stage("prediction") as conn:
        conn.execute("""
            UPDATE public.nba_prediction_runs SET state='failed',finished_at=clock_timestamp(),
                summary=summary || '{"error":"interrupted"}'::jsonb
            WHERE state='running' AND started_at < clock_timestamp()-interval '20 minutes'
        """)
    worker_safety.check_lease()
    write.execute("""
        UPDATE public.nba_worker_runs SET state='failed',finished_at=clock_timestamp(),
            stages=stages || '{"recovery":{"state":"failed","reason":"interrupted"}}'::jsonb
        WHERE state='running' AND started_at < clock_timestamp()-interval '20 minutes'
    """)


def ensure_receipt(write, day, fetch):
    """Refresh once if fewer than two minutes remain. Never reuse failed observations."""
    def fresh(margin):
        receipt = write.execute(slate_ingestion.READY_SQL, (day,)).fetchone()
        now = predictions.db_now(write)
        return bool(now.astimezone(players.EASTERN).date() == day and receipt and receipt["ready"]
                    and receipt["verified_at"] and timedelta(0) <= now - receipt["verified_at"]
                    < slate_ingestion.PUBLICATION_MAX_AGE - margin)

    if fresh(timedelta(minutes=2)):
        return True
    if predictions.db_now(write).astimezone(players.EASTERN).date() != day:
        return False
    worker_safety.check_lease()
    slate_ingestion.backfill(write, day, day, True, limit=1, refresh_recent=1, espn_fetch=fetch)
    return fresh(timedelta(0))


def run(lock, write, open_stage, flags, apply, code_version):
    if apply and not all(flags.get(k) for k in VARIABLES):
        return {"state": "failed", "error": "required_stage_disabled", "stages": {}}
    run_id = uuid4()
    write.autocommit = True
    stages = {}
    if not apply:
        worker_safety.read_only(write)
    with lock.transaction():
        if apply and not slate_ingestion.acquire_cycle(lock):
            return {"state": "incomplete", "reason": "worker_already_running", "stages": {}}
        with worker_safety.lease(lock) if apply else nullcontext():
            if apply:
                lock.execute("SET LOCAL idle_in_transaction_session_timeout='16min'")
                recover_stale(write, open_stage)
                write.execute("INSERT INTO public.nba_worker_runs (run_id) VALUES (%s)", (run_id,))
            result = "failed"
            try:
                result = run_stages(write, open_stage, flags, apply, code_version, run_id, stages)
                return {"state": result, "run_id": str(run_id), "stages": stages}
            except BaseException:
                stages["interruption"] = {"state": "failed", "reason": "cycle_aborted"}
                raise
            finally:
                if apply:
                    write.execute(
                        "UPDATE public.nba_worker_runs SET state=%s,stages=%s,finished_at=clock_timestamp() "
                        "WHERE run_id=%s AND state='running'", (result, Jsonb(stages), run_id))


def run_stages(write, open_stage, flags, apply, code_version, run_id, stages):
    def stage_connection(name):
        conn = open_stage(name)
        if not apply:
            worker_safety.read_only(conn)
        return conn

    def set_stage(name, state, **details):
        stages[name] = {"state": state, "checked_at": predictions.db_now(write).isoformat(), **details}
        if apply:
            write.execute("UPDATE public.nba_worker_runs SET stages=%s WHERE run_id=%s",
                          (Jsonb(stages), run_id))

    def execute(name, process):
        worker_safety.check_lease()
        set_stage(name, "running")
        try:
            details = process()
            set_stage(name, details.pop("state"), **details)
        except (db.psycopg.Error, db.HistoryUnavailable, ValueError, OSError, KeyError, TypeError) as error:
            set_stage(name, "failed", error=type(error).__name__)

    now = predictions.db_now(write)
    day = now.astimezone(players.EASTERN).date()

    # Share provider observations inside this run. Network failures are not cached.
    espn_fetch = lru_cache(maxsize=16)(espn_results.fetch_scoreboard)

    def ingest():
        report = slate_ingestion.backfill(
            write, day - timedelta(days=reconciliation.CHECK_DAYS - 1), day, apply,
            limit=6, refresh_recent=2, espn_fetch=espn_fetch,
        )
        return {"state": "incomplete" if report["unverified_days"] else "complete", **report}

    def settle():
        with stage_connection("settlement") as connection:
            report = reconciliation.run(connection, apply, day, predictions.db_now(write), fetch=espn_fetch)
        return {"state": "incomplete" if report["incomplete"] else "complete",
                "confirmed_through": report["results_confirmed_through"],
                "results_through": report["results_through"],
                "overdue": report["stuck"], "settled": report["settled"]}

    def refresh():
        directory = prepare_player_directory(pd.read_csv(ROOT / "nba_players_teams.csv"))
        with stage_connection("players") as connection:
            if apply:
                connection.autocommit = True
                admission = connection.execute("""
                    SELECT current_user AS role, current_database() AS db, active
                    FROM public.nba_player_stats_config
                """).fetchone()
                if admission != {"role": WORKER_ROLES["players"][0], "db": "postgres", "active": True}:
                    return {"state": "blocked", "reason": "player_backend_inactive"}
            report = players.run(connection, CURRENT_SEASON, directory["id"].tolist(), apply, fetch=None)
        coverage = report["coverage"]
        incomplete = ("unavailable" in report["game_outcomes"].values()
                      or coverage.get("missing_boxes") or coverage.get("unverified_days"))
        return {"state": "incomplete" if incomplete else "complete", "coverage": coverage}

    def predict():
        if apply and not ensure_receipt(write, day, espn_results.fetch_scoreboard):
            return {"state": "incomplete", "reason": "fresh_receipt_required"}
        with stage_connection("prediction") as connection:
            result = predictions.run(connection, apply, code_version=code_version)
        return {"state": result["state"], "slate_ready": result.get("slate_ready"),
                "prediction_run_id": result["run_id"]}

    execute("ingestion", ingest)
    for name, action in (("settlement", settle), ("players", refresh), ("prediction", predict)):
        if not flags[name]:
            set_stage(name, "disabled")
        elif name == "prediction" and not flags["settlement"]:
            set_stage(name, "blocked", reason="prediction_dependencies_disabled")
        elif name == "prediction" and stages["ingestion"]["state"] == "failed":
            set_stage(name, "blocked", reason="schedule_ingestion_failed")
        else:
            # Each consumer checks the persisted readiness it needs. An older
            # settlement gap does not stop retries or publication of other valid inputs.
            worker_safety.check_lease()
            execute(name, action)
    states = {stage["state"] for stage in stages.values()}
    result = ("failed" if "failed" in states else "incomplete" if
              states.intersection({"blocked", "incomplete", "disabled"}) else "complete")
    return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--json", type=Path, help="Write a sanitized run report.")
    args = parser.parse_args(argv)
    flags = {stage: os.getenv(var, "").lower() == "true" for stage, var in VARIABLES.items()}
    try:
        if args.apply:
            worker_safety.allow_schedule(os.environ)
            precheck()
        with connect("ingestion") as lock, connect("ingestion") as writer:
            report = run(lock, writer, connect, flags, args.apply, prediction_version())
    except (db.psycopg.Error, db.HistoryUnavailable, ValueError, OSError, worker_safety.LeaseLost) as error:
        report = {"state": "failed", "error": type(error).__name__}
    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.json:
        args.json.write_text(rendered + "\n", encoding="utf-8")
    return {"complete": 0, "incomplete": 10, "failed": 1}[report["state"]]


if __name__ == "__main__":
    sys.exit(main())
