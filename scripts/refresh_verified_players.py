"""Refresh validated NBA box scores on the scheduled worker, independent of Streamlit."""

import argparse
import os
from datetime import date
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd

import db
import worker_safety
from nba_stats import CURRENT_SEASON, prepare_player_directory
import verified_player_stats
from slate_ingestion import worker_lock


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="Publish to the configured player statistics database.")
    parser.add_argument("--limit", type=int, default=verified_player_stats.BATCH_SIZE)
    parser.add_argument("--recheck-from", type=date.fromisoformat, help="Reverify known finals from this ET date.")
    parser.add_argument("--json", type=Path, help="Save the report to this path.")
    args = parser.parse_args(argv)
    if args.apply and os.getenv("GITHUB_ACTIONS") == "true":
        parser.error("GitHub database writes require the coordinated worker")
    try:
        directory = prepare_player_directory(pd.read_csv(ROOT / "nba_players_teams.csv"))
        settings = db.load_settings(secrets={}, role="courtvision_player_ingest",
                                    prefix="COURTVISION_PLAYER_DB_")
        with db.connect(settings) as conn:
            if not args.apply:
                worker_safety.read_only(conn)
            with worker_lock(conn, lambda: db.connect(settings), args.apply):
                report = verified_player_stats.run(
                    conn, CURRENT_SEASON, directory["id"].tolist(), args.apply,
                    limit=args.limit, recheck_from=args.recheck_from,
                )
        rendered = json.dumps(report, indent=2)
        print(rendered)
        if args.json:
            args.json.write_text(rendered + "\n", encoding="utf-8")
        return 10 if ("unavailable" in report["game_outcomes"].values()
                      or report["coverage"].get("missing_boxes")
                      or report["coverage"].get("unverified_days")) else 0
    except (OSError, ValueError, db.HistoryUnavailable, db.psycopg.Error) as error:
        print(f"Verified player refresh failed ({type(error).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
