"""Settle pending predictions from confirmed final results, from any machine.

This is the job behind the daily cloud workflow. It needs neither the app to
be open nor a personal computer to be on:

1. Load the same team results the app uses (the saved snapshot extended with
   ESPN finals matched to the saved schedule; see ``espn_results``).
2. Read the still-unresolved predictions from PostgreSQL (read-only).
3. For each one whose game is final, record the winner through
   ``nba_predictions.update_prediction_results`` and ``db.record_results``.

What it never does: create or edit a prediction, change a probability, a
tipoff or any pregame field, delete anything, or overwrite a result. The
database itself only accepts a winner on an unresolved row, for one of its two
teams, at least 90 minutes after tipoff, and this job applies the same
90-minute rule before sending anything. Re-running is harmless.

Use --canonical-db after installing the durable reconciliation migration.
Dry run by default: nothing is written unless --apply is given.
Exit codes: 0 complete, 1 operational error, 10 unresolved overdue
predictions, rejected writes, or incomplete coverage.

Recovery example (settle everything pending from December 2 onward):
    python scripts/settle_predictions.py --since 2026-12-02 --apply
"""
import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pandas as pd  # noqa: E402

import db  # noqa: E402
import nba_predictions as nba  # noqa: E402
import reconciliation
import worker_safety
from slate_ingestion import worker_lock  # noqa: E402

STATUS_JSON = Path("data") / "settlement_status.json"
STATUS_SCHEMA_VERSION = 1
SETTLE_DELAY = timedelta(minutes=90)  # the database enforces the same rule
STUCK_AFTER_DAYS = 2

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_INCOMPLETE = 10


def _safe(error):
    return f"{type(error).__name__}: {str(error)[:200]}"


def _utc(value):
    stamp = pd.to_datetime(value, utc=True, errors="coerce")
    return None if pd.isna(stamp) else stamp.to_pydatetime()


def plan_settlement(pending, winners, now):
    """Sort pending predictions into what can be settled now and what cannot.

    Returns a dict of lists; ``eligible`` maps game ID to winner team ID.
    """
    plan = {"eligible": {}, "eligible_games": [], "no_result": [],
            "too_early": [], "mismatch": []}
    for row in pending:
        game_id = nba._normalize_game_id(row["game_id"])
        winner = winners.get(game_id)
        label = {"game_id": game_id, "game_date": str(row["game_date"]),
                 "game": f"{row['away_team']} @ {row['home_team']}"}
        if winner is None:
            plan["no_result"].append(label)
            continue
        if str(winner) not in (str(row["home_team_id"]), str(row["away_team_id"])):
            plan["mismatch"].append(label)
            continue
        tipoff = _utc(row.get("tipoff_utc"))
        if tipoff is not None and now < tipoff + SETTLE_DELAY:
            plan["too_early"].append(label)
            continue
        plan["eligible"][game_id] = str(winner)
        plan["eligible_games"].append({
            **label,
            "winner": row["home_team"]
            if str(winner) == str(row["home_team_id"]) else row["away_team"],
        })
    return plan


def read_status(root):
    path = Path(root) / STATUS_JSON
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def compute_status(old, settled, error, now, run_url):
    """New status document: changes only when something settled or failed."""
    status = {
        "schema_version": STATUS_SCHEMA_VERSION,
        "last_settlement": (old or {}).get("last_settlement"),
        "last_error": None,
    }
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if settled:
        status["last_settlement"] = {
            "utc": stamp, "games_settled": settled, "run_url": run_url,
        }
    if error:
        previous = (old or {}).get("last_error") or {}
        status["last_error"] = {
            "message": error,
            "first_seen_utc": (
                previous.get("first_seen_utc")
                if previous.get("message") == error else stamp
            ),
        }
    return status


def write_status_if_changed(root, status):
    path = Path(root) / STATUS_JSON
    text = json.dumps(status, indent=2, sort_keys=True) + "\n"
    if path.exists() and path.read_text(encoding="utf-8") == text:
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)
    return True


def run(apply, since=None, now=None, today=None, load=None,
        read=None, record=None, root=ROOT, write_status=False,
        env=None, canonical=False, fetch=None):
    """Settle what can be settled; returns (exit code, outcome dict)."""
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    today = today or nba._today_eastern()
    if canonical:
        return run_canonical(apply, since, now, today, root, write_status, env, fetch)
    load = load or nba.load_current_season_team_games
    read = read or (lambda since: db.read_pending(since, settleable_only=True))
    record = record or (lambda winners: db.record_results(winners, detailed=True))
    run_url = None
    if env.get("GITHUB_RUN_ID"):
        run_url = (
            f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/"
            f"{env.get('GITHUB_REPOSITORY', '')}/actions/runs/{env['GITHUB_RUN_ID']}"
        )

    outcome = {
        "mode": "apply" if apply else "dry-run", "since": since,
        "results_through": None, "results_confirmed_through": None,
        "pending": 0, "settled": 0, "no_result": [], "too_early": [],
        "mismatch": [], "stuck": 0, "error": None, "error_category": None,
        "warning": None,
    }
    error = None
    try:
        results = load()
        outcome["results_through"] = results.attrs.get("latest_game_date")
        outcome["results_confirmed_through"] = results.attrs.get("complete_through")
        outcome["warning"] = results.attrs.get("warning")
        winners = nba.extract_completed_results(results)
        pending = read(since)
        outcome["pending"] = len(pending)
        plan = plan_settlement(pending, winners, now)
        for key in ("no_result", "too_early", "mismatch"):
            outcome[key] = plan[key]
        outcome["eligible"] = len(plan["eligible"])
        outcome["eligible_games"] = plan["eligible_games"]
        if apply and plan["eligible"]:
            written = record(plan["eligible"])
            if isinstance(written, dict):
                outcome["prediction_outcomes"] = [
                    {**item, "state": written.get(item["game_id"], "write_rejected")}
                    for item in plan["eligible_games"]
                ]
                outcome["settled"] = sum(
                    item["state"] == "settled" for item in outcome["prediction_outcomes"]
                )
            else:
                outcome["settled"] = int(written)
                if outcome["settled"] < len(plan["eligible"]):
                    outcome["undifferentiated_writes"] = True
        cutoff = (today - timedelta(days=STUCK_AFTER_DAYS)).isoformat()
        unresolved = plan["no_result"] + plan["mismatch"] + plan["too_early"] + [
            item for item in outcome.get("prediction_outcomes", [])
            if item["state"] not in {"settled", "already_settled"}
        ]
        outcome["stuck"] = sum(item["game_date"] <= cutoff for item in unresolved)
        outcome["pending_remaining"] = len(pending) - outcome["settled"] - sum(
            item["state"] == "already_settled" for item in outcome.get("prediction_outcomes", [])
        )
    except db.HistoryUnavailable as exc:
        error = f"Prediction database unavailable ({exc})"
        outcome["error_category"] = exc.category
    except Exception as exc:  # results could not be loaded, etc.
        error = f"Settlement failed ({_safe(exc)})"

    outcome["error"] = error
    code = (
        EXIT_ERROR if error else EXIT_INCOMPLETE
        if outcome["stuck"] or outcome.get("undifferentiated_writes") or any(
            item["state"] in {"write_rejected", "settled_conflict"}
            for item in outcome.get("prediction_outcomes", [])
        ) else EXIT_OK
    )
    outcome["exit_code"] = code
    outcome["status_file_changed"] = False
    if apply and write_status:
        new_status = compute_status(
            read_status(root), outcome["settled"], error, now, run_url
        )
        outcome["status_file_changed"] = write_status_if_changed(root, new_status)
    return code, outcome


def run_canonical(apply, since, now, today, root, write_status, env, fetch):
    outcome = {
        "mode": "apply" if apply else "dry-run", "since": since,
        "backend": "canonical_postgres", "results_through": None,
        "results_confirmed_through": None, "pending": None, "settled": 0,
        "no_result": [], "too_early": [], "mismatch": [], "stuck": 0,
        "warning": None, "error": None, "status_file_changed": False,
    }
    try:
        settings = db.load_settings(environ=env, secrets={}, role="courtvision_reconcile",
                                    prefix="COURTVISION_RECONCILE_DB_")
        with db.connect(settings) as connection:
            if not apply:
                worker_safety.read_only(connection)
            with worker_lock(connection, lambda: db.connect(settings), apply):
                outcome.update(reconciliation.run(connection, apply, today, now, since, fetch))
        code = EXIT_INCOMPLETE if outcome["incomplete"] else EXIT_OK
    except (db.HistoryUnavailable, db.psycopg.Error, ValueError) as error:
        # Database exception details can contain deployment configuration.
        outcome["error"] = (
            str(error) if isinstance(error, ValueError) else
            f"Canonical database operation failed ({type(error).__name__})."
        )
        code = EXIT_ERROR
    outcome["exit_code"] = code
    if apply and write_status:
        run_id = env.get("GITHUB_RUN_ID")
        run_url = f"{env.get('GITHUB_SERVER_URL', 'https://github.com')}/{env.get('GITHUB_REPOSITORY', '')}/actions/runs/{run_id}" if run_id else None
        old = read_status(root)
        status = compute_status(old, outcome["settled"], outcome["error"], now, run_url)
        if code != EXIT_ERROR:
            status["reconciliation"] = {
                key: outcome[key] for key in (
                    "coverage_start", "results_through", "results_confirmed_through",
                    "reconciliation_queue_unresolved", "pending_remaining", "pending_overdue",
                    "days_unavailable", "prediction_counts", "incomplete",
                )
            }
        elif old and "reconciliation" in old:
            status["reconciliation"] = old["reconciliation"]
        outcome["status_file_changed"] = write_status_if_changed(root, status)
    return code, outcome


def render(outcome):
    lines = [f"Prediction settlement ({outcome['mode']})"]
    if outcome["since"]:
        lines.append(f"  Only predictions from {outcome['since']} onward.")
    lines.append(
        f"  Results through {outcome['results_through']} "
        f"(confirmed through {outcome['results_confirmed_through']})."
    )
    if outcome["warning"]:
        lines.append(f"  Note: {outcome['warning']}")
    lines.append(
        f"  Pending predictions: {outcome['pending']}; settled this run: "
        f"{outcome['settled']}; eligible: {outcome.get('eligible', 0)}."
    )
    if outcome["mode"] == "dry-run" and outcome.get("eligible_games"):
        lines.append("  Would record (nothing is written in a dry run):")
        for item in outcome["eligible_games"][:60]:
            lines.append(
                f"    {item['game_date']}  {item['game']}  -> winner {item['winner']}"
            )
    for key, text in (
        ("no_result", "waiting for a final result"),
        ("too_early", "final, waiting for the 90-minute rule"),
        ("mismatch", "result does not match the game's teams (not recorded)"),
    ):
        if outcome[key]:
            names = ", ".join(f"{i['game']} ({i['game_date']})" for i in outcome[key][:6])
            lines.append(f"  {len(outcome[key])} {text}: {names}")
    if outcome["stuck"]:
        lines.append(f"  {outcome['stuck']} overdue predictions remain unresolved.")
    if "prediction_outcomes" in outcome:
        if "pending_remaining" in outcome:
            lines.append(f"  Pending remaining: {outcome['pending_remaining']}.")
        for item in outcome["prediction_outcomes"][:60]:
            lines.append(f"    {item['game_date']}  {item['game']}  -> {item['state']}")
    if outcome.get("days_unavailable"):
        lines.append(f"  ESPN unavailable on {len(outcome['days_unavailable'])} checked day(s).")
    if outcome["error"]:
        lines.append(f"  ERROR: {outcome['error']}")
    lines.append(f"  Exit {outcome['exit_code']}.")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true",
                        help="Record results (default: dry run, no writes).")
    parser.add_argument("--canonical-db", action="store_true",
                        help="Use the migrated PostgreSQL game and reconciliation tables.")
    parser.add_argument("--since", type=date.fromisoformat,
                        help="Only predictions with a game date on or after YYYY-MM-DD.")
    parser.add_argument("--write-status", action="store_true",
                        help="With --apply, update data/settlement_status.json "
                             "when something settled or the error changed.")
    parser.add_argument("--json", type=Path, help="Write the outcome as JSON here.")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)

    since = args.since.isoformat() if args.since else None
    if args.apply and os.environ.get("GITHUB_ACTIONS") == "true":
        parser.error("GitHub settlement writes require the coordinated worker")
    if not args.canonical_db:
        try:
            if db.canonical_settlement_active():
                raise db.HistoryUnavailable("The database requires the --canonical-db settlement backend.")
        except db.HistoryUnavailable as error:
            print(f"Settlement cannot start: {error}", file=sys.stderr)
            return EXIT_ERROR
    code, outcome = run(
        args.apply, since=since, root=args.root, write_status=args.write_status,
        canonical=args.canonical_db,
    )
    print(render(outcome))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(outcome, indent=2, default=str),
                             encoding="utf-8")
    return code


if __name__ == "__main__":
    sys.exit(main())
