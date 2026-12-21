"""Publish Phase 1's verified schedule using the restricted ingestion role."""

import argparse
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd

import canonical_schedule
import db
import nba_predictions
import slate_ingestion


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--schedule", type=Path, default=(
        ROOT / "data" / f"nba_schedule_{nba_predictions.CURRENT_SEASON}.csv"
    ))
    parser.add_argument("--apply", action="store_true", help="Write to the configured game database.")
    args = parser.parse_args(argv)
    if args.apply and os.getenv("GITHUB_ACTIONS") == "true":
        parser.error("GitHub database writes require the coordinated worker")
    try:
        rows = pd.read_csv(args.schedule, dtype=str, keep_default_na=False)
        if not set(canonical_schedule.REQUIRED + canonical_schedule.EXTRA) <= set(rows):
            raise ValueError("The schedule has no canonical publication columns.")
        records = canonical_schedule.merge_official(rows.to_dict("records"), {}).values()
        records = [row for row in records if row.get(canonical_schedule.OFFICIAL_COLUMN)]
        if not records:
            raise ValueError("No verified official games are available to publish.")
        if args.apply:
            settings = db.load_settings(secrets={}, role="courtvision_ingest",
                                        prefix="COURTVISION_INGEST_DB_")
            with db.connect(settings) as conn:
                if slate_ingestion.installed(conn):
                    raise ValueError("Use ingest_nba_schedule.py for independent slate verification")
                canonical_schedule.upsert_postgres(conn, records)
        print(f"Canonical game publication {'applied' if args.apply else 'preview'}: {len(records)} source rows.")
        return 0
    except (OSError, ValueError, db.HistoryUnavailable, db.psycopg.Error) as error:
        print(f"Canonical game publication failed ({type(error).__name__}).", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
