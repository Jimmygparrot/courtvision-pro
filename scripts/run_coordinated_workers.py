"""Run database-backed NBA workers in dependency order with one shared lock."""
import argparse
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
    return db.connect(db.load_settings(secrets={}, role=role, prefix=prefix))


def run(lock, write, open_stage, flags, apply, code_version):
    run_id = uuid4()
    write.autocommit = True
    stages = {}

    def set_stage(name, state, **details):
        stages[name] = {"state": state, "checked_at": predictions.db_now(write).isoformat(), **details}
        if apply:
            write.execute("UPDATE public.nba_worker_runs SET stages=%s WHERE run_id=%s",
                          (Jsonb(stages), run_id))

    def execute(name, process):
        set_stage(name, "running")
        try:
            details = process()
            set_stage(name, details.pop("state"), **details)
        except (db.psycopg.Error, db.HistoryUnavailable, ValueError, OSError) as error:
            set_stage(name, "failed", error=type(error).__name__)

    with lock.transaction():
        if apply and not slate_ingestion.acquire_cycle(lock):
            return {"state": "incomplete", "reason": "worker_already_running", "stages": {}}
        if apply:
            lock.execute("SET LOCAL idle_in_transaction_session_timeout='0'")
            write.execute("INSERT INTO public.nba_worker_runs (run_id) VALUES (%s)", (run_id,))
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
            with open_stage("settlement") as connection:
                report = reconciliation.run(connection, apply, day, predictions.db_now(write), fetch=espn_fetch)
            return {"state": "incomplete" if report["incomplete"] else "complete",
                    "confirmed_through": report["results_confirmed_through"],
                    "results_through": report["results_through"],
                    "overdue": report["stuck"], "settled": report["settled"]}

        def refresh():
            directory = prepare_player_directory(pd.read_csv(ROOT / "nba_players_teams.csv"))
            with open_stage("players") as connection:
                report = players.run(connection, CURRENT_SEASON, directory["id"].tolist(), apply)
            coverage = report["coverage"]
            incomplete = ("unavailable" in report["game_outcomes"].values()
                          or coverage.get("missing_boxes") or coverage.get("unverified_days"))
            return {"state": "incomplete" if incomplete else "complete", "coverage": coverage}

        def predict():
            with open_stage("prediction") as connection:
                result = predictions.run(connection, apply, code_version=code_version)
            return {"state": result["state"], "slate_ready": result.get("slate_ready"),
                    "prediction_run_id": result["run_id"]}

        execute("ingestion", ingest)
        for name, action in (("settlement", settle), ("players", refresh), ("prediction", predict)):
            if not flags[name]:
                set_stage(name, "disabled")
            elif name == "prediction" and (not flags["settlement"] or not flags["players"]):
                set_stage(name, "blocked", reason="prediction_dependencies_disabled")
            elif stages["ingestion"]["state"] == "failed":
                set_stage(name, "blocked", reason="schedule_ingestion_failed")
            else:
                # Each consumer checks the persisted readiness it needs. An older
                # settlement gap does not stop retries or publication of other valid inputs.
                lock.execute("SELECT 1")
                execute(name, action)
        states = {stage["state"] for stage in stages.values()}
        result = ("failed" if "failed" in states else "incomplete" if
                  states.intersection({"blocked", "incomplete"}) else "complete")
        if apply:
            write.execute("UPDATE public.nba_worker_runs SET state=%s,finished_at=clock_timestamp() WHERE run_id=%s",
                          (result, run_id))
        return {"state": result, "run_id": str(run_id), "stages": stages}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--json", type=Path, help="Write a sanitized run report.")
    args = parser.parse_args(argv)
    flags = {stage: os.getenv(var, "").lower() == "true" for stage, var in VARIABLES.items()}
    try:
        with connect("ingestion") as lock, connect("ingestion") as writer:
            report = run(lock, writer, connect, flags, args.apply, prediction_version())
    except (db.psycopg.Error, db.HistoryUnavailable, ValueError, OSError) as error:
        report = {"state": "failed", "error": type(error).__name__}
    rendered = json.dumps(report, indent=2)
    print(rendered)
    if args.json:
        args.json.write_text(rendered + "\n", encoding="utf-8")
    return {"complete": 0, "incomplete": 10, "failed": 1}[report["state"]]


if __name__ == "__main__":
    sys.exit(main())
