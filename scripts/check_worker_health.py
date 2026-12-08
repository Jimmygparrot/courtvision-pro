"""Report a missing, stuck or incomplete coordinated run without writing to PostgreSQL."""
from datetime import timedelta
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import db

MAX_AGE = timedelta(minutes=40)


def classify(row, now):
    if not row or now - row["started_at"] > MAX_AGE:
        return "missed_run"
    if row["state"] == "running" and now - row["started_at"] > timedelta(minutes=20):
        return "stuck_run"
    return row["state"]


def main():
    try:
        with db.connect(db.load_settings(secrets={})) as conn:
            conn.read_only = True
            row = conn.execute(
                "SELECT started_at,state FROM public.nba_worker_runs ORDER BY started_at DESC LIMIT 1"
            ).fetchone()
            now = conn.execute("SELECT clock_timestamp() AS stamp").fetchone()["stamp"]
            state = classify(row, now)
    except (db.psycopg.Error, db.HistoryUnavailable):
        state = "health_unavailable"
    print(state)
    return 0 if state in {"complete", "running"} else 1


if __name__ == "__main__":
    sys.exit(main())
