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

Dry run by default: nothing is written unless ``--apply`` is given.
Exit codes: 0 done, 1 error (results or database unavailable), 10 some
predictions older than a day still have no result (will be retried).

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
        env=None):
    """Settle what can be settled; returns (exit code, outcome dict)."""
    env = os.environ if env is None else env
    now = now or datetime.now(timezone.utc)
    today = today or nba._today_eastern()
    load = load or nba.load_current_season_team_games
    read = read or (lambda since: db.read_pending(since, settleable_only=True))
    record = record or nba.update_prediction_results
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
            outcome["settled"] = int(record(plan["eligible"]))
        cutoff = (today - timedelta(days=STUCK_AFTER_DAYS)).isoformat()
        outcome["stuck"] = sum(
            1 for item in plan["no_result"] if item["game_date"] <= cutoff
        )
    except db.HistoryUnavailable as exc:
        error = f"Prediction database unavailable ({exc})"
        outcome["error_category"] = exc.category
    except Exception as exc:  # results could not be loaded, etc.
        error = f"Settlement failed ({_safe(exc)})"

    outcome["error"] = error
    code = (
        EXIT_ERROR if error else EXIT_INCOMPLETE if outcome["stuck"] else EXIT_OK
    )
    outcome["exit_code"] = code
    outcome["status_file_changed"] = False
    if apply and write_status:
        new_status = compute_status(
            read_status(root), outcome["settled"], error, now, run_url
        )
        outcome["status_file_changed"] = write_status_if_changed(root, new_status)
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
        lines.append(f"  {outcome['stuck']} older than {STUCK_AFTER_DAYS} days still lack a result.")
    if outcome["error"]:
        lines.append(f"  ERROR: {outcome['error']}")
    lines.append(f"  Exit {outcome['exit_code']}.")
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--apply", action="store_true",
                        help="Record results (default: dry run, no writes).")
    parser.add_argument("--since", type=date.fromisoformat,
                        help="Only predictions with a game date on or after YYYY-MM-DD.")
    parser.add_argument("--write-status", action="store_true",
                        help="With --apply, update data/settlement_status.json "
                             "when something settled or the error changed.")
    parser.add_argument("--json", type=Path, help="Write the outcome as JSON here.")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)

    code, outcome = run(
        args.apply, since=args.since.isoformat() if args.since else None,
        root=args.root, write_status=args.write_status,
    )
    print(render(outcome))
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(outcome, indent=2, default=str),
                             encoding="utf-8")
    return code


if __name__ == "__main__":
    sys.exit(main())
