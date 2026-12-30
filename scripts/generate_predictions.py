"""Preview or publish today's automatic pregame NBA predictions."""

import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import automatic_predictions
import db
import worker_safety
import slate_ingestion


def prediction_version():
    if version := os.getenv("COURTVISION_CODE_VERSION"):
        return version
    modules = ("automatic_predictions.py", "nba_predictions.py", "player_projection.py",
               "verified_player_stats.py", "slate_ingestion.py")
    fingerprint = sha256(b"".join((ROOT / name).read_bytes() for name in modules)).hexdigest()
    return f"local-sha256:{fingerprint}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Publish pregame snapshots.")
    parser.add_argument("--json", type=Path, help="Write the run report.")
    args = parser.parse_args(argv)
    if args.apply and os.getenv("GITHUB_ACTIONS") == "true":
        parser.error("GitHub database writes require the coordinated worker")
    try:
        settings = db.load_settings(secrets={}, role="courtvision_predict", prefix="COURTVISION_PREDICT_DB_")
        version = prediction_version()
        with db.connect(settings) as connection:
            if not args.apply:
                worker_safety.read_only(connection)
            if not slate_ingestion.installed(connection):
                raise ValueError("Install migration 06 before running the scheduled prediction worker")
            with slate_ingestion.worker_lock(connection, lambda: db.connect(settings), args.apply):
                report = automatic_predictions.run(connection, args.apply, code_version=version)
    except (db.HistoryUnavailable, db.psycopg.Error, ValueError) as error:
        report = {"state": "failed", "error": type(error).__name__}
    output = json.dumps(report, indent=2)
    print(output)
    if args.json:
        args.json.write_text(output + "\n", encoding="utf-8")
    return {"complete": 0, "incomplete": 10, "failed": 1}[report["state"]]


if __name__ == "__main__":
    sys.exit(main())
