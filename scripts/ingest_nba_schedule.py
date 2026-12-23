"""Inspect or backfill independent daily NBA schedule receipts."""
import argparse
import os
from datetime import date, datetime, timedelta
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db
import worker_safety
from slate_ingestion import backfill, worker_lock
from verified_player_stats import EASTERN


def main(argv=None):
    today = datetime.now(EASTERN).date()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--from-date", type=date.fromisoformat, default=today - timedelta(days=2))
    parser.add_argument("--through", type=date.fromisoformat, default=today)
    parser.add_argument("--limit", type=int, default=8)
    parser.add_argument("--refresh", action="store_true", help="Recheck even verified dates.")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args(argv)
    if args.apply and os.getenv("GITHUB_ACTIONS") == "true":
        parser.error("GitHub database writes require the coordinated worker")
    try:
        settings = db.load_settings(secrets={}, role="courtvision_ingest", prefix="COURTVISION_INGEST_DB_")
        with db.connect(settings) as connection:
            if not args.apply:
                worker_safety.read_only(connection)
            with worker_lock(connection, lambda: db.connect(settings), args.apply):
                report = backfill(connection, args.from_date, args.through, args.apply,
                                  limit=args.limit, refresh=args.refresh)
    except (db.psycopg.Error, db.HistoryUnavailable, ValueError) as error:
        print(f"NBA schedule ingestion failed ({type(error).__name__}).", file=sys.stderr)
        return 1
    print(json.dumps(report, indent=2))
    return 10 if report["unverified_days"] else 0


if __name__ == "__main__":
    sys.exit(main())
