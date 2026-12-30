"""Database-backed NBA result reconciliation and prediction settlement."""

from collections import Counter, defaultdict
from datetime import timedelta
from zoneinfo import ZoneInfo

from reviewed_finals import reviewed_delay
import espn_results
import slate_ingestion
import worker_safety

SETTLE_DELAY = timedelta(minutes=90)
OVERDUE_DAYS = 2
CHECK_DAYS = 14
EASTERN = ZoneInfo("America/New_York")
TERMINAL = {"settled", "already_settled", "canceled"}
DEFERRED = {"postponed"}
CONFLICTS = {"mapping_mismatch", "conflicting_final", "invalid_final"}

GAMES_SQL = "SELECT * FROM public.nba_reconciliation_games"
DAYS_SQL = "SELECT * FROM public.nba_reconciliation_days WHERE game_date <= %s"
PENDING_SQL = """
    SELECT * FROM public.nba_prediction_backlog
    ORDER BY game_date, kind, prediction_key
"""


def read_games(connection):
    games = {}
    for game in connection.execute(GAMES_SQL).fetchall():
        tipoff = game["tipoff_utc"]
        game["game_date"] = tipoff.astimezone(EASTERN).date() if tipoff else None
        games[game["game_id"]] = game
    return games


def dates_between(first, last):
    return [first + timedelta(days=i) for i in range((last - first).days + 1)]


def select_days(start, today, checked, games):
    # Keep today's results flowing and rotate old gaps even if they cannot
    # currently be resolved. Newer final results never advance this worklist.
    recent = set(dates_between(max(start, today - timedelta(days=2)), today))
    known = {
        g["game_date"] for g in games.values()
        if g["game_date"] and g["game_date"] <= today
        and g["winner"] is None and g["status"] not in {"canceled", "postponed"}
    }
    due = (set(dates_between(start, today)) | known) - recent
    due = [
        day for day in due
        if day in known or day not in checked or checked[day]["issues"] != 0
    ]
    due.sort(key=lambda day: (
        day in checked, checked[day]["attempted_at"] if day in checked else None, day
    ))
    return sorted(recent | set(due[:max(0, CHECK_DAYS - len(recent))]))


def confirmed_through(start, today, checked, games):
    blocked = {
        game["game_date"] for game in games.values()
        if game.get("last_state") in CONFLICTS or (
            game["winner"] is None and game["status"] not in {"canceled", "postponed"}
        )
    }
    through = start - timedelta(days=1)
    for day in dates_between(start, today):
        if day in blocked or day not in checked or checked[day]["issues"] != 0:
            break
        through = day
    return through


def valid_scores(home, away):
    return home is not None and away is not None and min(home, away) >= 0 and home != away


def evidence(game, event, now):
    """Validate both provider identities and scores before proposing a result."""
    if event and (event["id"] != game["espn_event_id"]
                  or ("start_utc" in event and event["start_utc"] != game["tipoff_utc"]
                      and not reviewed_delay(game["game_id"], game["tipoff_utc"],
                                             game["home_team_id"], game["away_team_id"],
                                             game["status"], game["home_score"], game["away_score"], event))
                  or event["key"] != (game["home_team_id"], game["away_team_id"])):
        return "mapping_mismatch", None
    if game["status"] in {"canceled", "postponed"}:
        return ("conflicting_final" if event and event["final"] else game["status"]), None
    official = game["status"] == "final" and valid_scores(game["home_score"], game["away_score"])
    mapped = event if event and event["final"] else None
    if not official and not mapped:
        return ("already_reconciled" if game["winner"] else "awaiting_final"), None
    args = (game["game_id"], None, None, None, None, None)
    if mapped:
        home, away = mapped["home"]["score"], mapped["away"]["score"]
        if official and (home, away) != (game["home_score"], game["away_score"]):
            return "conflicting_final", None
        args = (game["game_id"], mapped["id"], *mapped["key"], home, away)
    else:
        home, away = game["home_score"], game["away_score"]
    if not valid_scores(home, away):
        return "invalid_final", None
    if game["reconciled_at"] is not None and (home, away) != (
        game["final_home_score"], game["final_away_score"]
    ):
        return "conflicting_final", None
    if game["tipoff_utc"] is None or now < game["tipoff_utc"] + SETTLE_DELAY:
        return "too_early", None
    if game["winner"]:
        return "already_reconciled", None
    return "ready", (args, home, away)


def result_state(game, prediction, now):
    if not prediction["identity_verified"]:
        return "unverified_recovered"
    if game is None:
        return "missing_game"
    if (prediction["home_team_id"], prediction["away_team_id"]) != (
        game["home_team_id"], game["away_team_id"]
    ):
        return "team_mismatch"
    if game["status"] in {"canceled", "postponed"}:
        return game["status"]
    if not game["winner"]:
        return "awaiting_final"
    if not game["tipoff_utc"] or prediction["created_at"] >= game["tipoff_utc"]:
        return "pregame_unverified"
    latest_tipoff = max(game["tipoff_utc"], prediction["tipoff_utc"] or game["tipoff_utc"])
    return "too_early" if now < latest_tipoff + SETTLE_DELAY else "ready"


def read_scoreboard(day, fetch):
    provider_unavailable = False
    issues = 0
    events = {}
    try:
        payload = fetch(day)
        parsed, rejected = espn_results._parse_events(payload, espn_results._team_lookup(), day)
        issues = len(rejected)
        counts = Counter(event["id"] for event in parsed)
        pairs = Counter(event["key"] for event in parsed)
        for event in parsed:
            if (event["date"] != day or counts[event["id"]] != 1
                    or pairs[event["key"]] != 1 or not event["provider_id"]):
                issues += 1
            else:
                events[event["id"]] = event
    except (espn_results.EspnUnavailable, AttributeError, KeyError, TypeError, ValueError):
        provider_unavailable = True
    return events, issues, provider_unavailable


def on_day(connection, day, games, checked, apply, now, scoreboard):
    events, issues, provider_unavailable = scoreboard
    expected = {game["espn_event_id"] for game in games if game["espn_event_id"]}
    issues += sum(
        event["id"] not in expected and event["status"] not in espn_results.NOT_PLAYED_STATUSES
        for event in events.values()
    )
    invalid_feed = bool(issues)
    states = {}
    for game in games:
        if (invalid_feed and game["status"] not in {"canceled", "postponed"}
                and game["espn_event_id"] and game["espn_event_id"] not in events):
            state, facts = "mapping_mismatch", None
        elif provider_unavailable and game["last_state"] in CONFLICTS:
            state, facts = game["last_state"], None
        else:
            state, facts = evidence(game, events.get(game["espn_event_id"]), now)
        if facts:
            params, home, away = facts
            state = (
                connection.execute(
                    "SELECT public.reconcile_nba_game(%s,%s,%s,%s,%s,%s) AS state", params
                ).fetchone()["state"] if apply else "would_reconcile"
            )
            if state in {"reconciled", "already_reconciled", "would_reconcile"}:
                game.update(winner=game["home_team_id"] if home > away else game["away_team_id"],
                            final_home_score=home, final_away_score=away)
        if state in CONFLICTS:
            issues += 1
            game["winner"] = None
        if apply:
            connection.execute(
                "SELECT public.note_nba_reconciliation_game(%s,%s)", (game["game_id"], state)
            )
        states[game["game_id"]] = state
    if apply:
        connection.execute(
            "SELECT public.note_nba_reconciliation_day(%s,%s)",
            (day, None if provider_unavailable else issues),
        )
    previous = checked.get(day, {})
    checked[day] = {
        "attempted_at": now,
        "issues": previous.get("issues") if provider_unavailable else issues,
        "provider_state": "unavailable" if provider_unavailable else "checked",
    }
    return states, provider_unavailable


def run(connection, apply, today, now, since=None, fetch=None):
    """Reconcile selected days, then account for every in-scope prediction."""
    fetch = fetch or espn_results.fetch_scoreboard
    connection.autocommit = True
    config = connection.execute(
        "SELECT coverage_start, enforce_canonical FROM public.nba_reconciliation_config"
    ).fetchone()
    if not config or not config["coverage_start"] or config["coverage_start"] > today:
        raise ValueError("Configure an audited reconciliation coverage start before running.")
    if apply and not config["enforce_canonical"]:
        raise ValueError("Canonical settlement is inactive. Preview and complete cutover before applying.")

    start = config["coverage_start"]
    games = read_games(connection)
    evidence_required = slate_ingestion.installed(connection)
    ready = {r["game_date"] for r in connection.execute(
        "SELECT game_date FROM public.nba_schedule_readiness WHERE ready AND game_date<=%s", (today,),
    ).fetchall()} if evidence_required else None
    checked = {d["game_date"]: d for d in connection.execute(DAYS_SQL, (today,)).fetchall()
               if ready is None or d["game_date"] in ready}
    by_day = defaultdict(list)
    for game in games.values():
        by_day[game["game_date"]].append(game)
    days = select_days(start, today, checked, games)
    states, unavailable = {}, []
    for day in days:
        board = read_scoreboard(day, fetch)
        if apply:
            worker_safety.check_lease()
        with connection.transaction():
            if ready is not None and day not in ready:
                board = ({}, board[1] + 1, board[2])
            updates, failed = on_day(connection, day, by_day[day], checked, apply, now, board)
        states.update(updates)
        if failed:
            unavailable.append(day.isoformat())

    if apply:
        games = read_games(connection)
        checked = {d["game_date"]: d for d in connection.execute(DAYS_SQL, (today,)).fetchall()}
    outcomes, overdue, overdue_after_apply = [], 0, 0
    matched_cutoff = today - timedelta(days=OVERDUE_DAYS)
    pending = connection.execute(PENDING_SQL).fetchall()
    for p in pending:
        game = games.get(p["game_id"])
        state = result_state(game, p, now)
        issue = states.get(p["game_id"], (game or {}).get("last_state"))
        if issue in CONFLICTS and state not in {
            "team_mismatch", "unverified_recovered"
        }:
            state = issue
        if state == "ready" and ready is not None and game["game_date"] not in ready:
            state = "unverified_schedule"
        if state == "ready" and since and p["game_date"].isoformat() < since:
            state = "outside_scope"
        if state == "ready":
            if apply:
                worker_safety.check_lease()
            state = (
                connection.execute(
                    "SELECT public.settle_canonical_prediction(%s,%s) AS state",
                    (p["kind"], p["prediction_key"]),
                ).fetchone()["state"] if apply else "would_settle"
            )
        due_date = max(p["game_date"], (game or {}).get("game_date") or p["game_date"])
        is_overdue = due_date <= matched_cutoff and state not in TERMINAL | DEFERRED
        overdue += is_overdue
        overdue_after_apply += is_overdue and state != "would_settle"
        outcomes.append({
            "game_id": p["game_id"], "game_date": p["game_date"].isoformat(),
            "game": f"{p['away_team']} @ {p['home_team']}",
            "kind": p["kind"], "prediction_key": p["prediction_key"],
            "state": state, "overdue": is_overdue,
        })

    counts = Counter(item["state"] for item in outcomes)
    if ready is not None:
        ready = {r["game_date"] for r in connection.execute(
            "SELECT game_date FROM public.nba_schedule_readiness WHERE ready AND game_date<=%s", (today,),
        ).fetchall()}
        checked = {day: evidence for day, evidence in checked.items() if day in ready}
    through = confirmed_through(start, today, checked, games)
    latest = max((g["game_date"] for g in games.values() if g["winner"]), default=None)
    unresolved = sum(
        game["winner"] is None and game["status"] != "canceled"
        and (game["game_date"] is None or game["game_date"] <= today)
        for game in games.values()
    )
    remaining = len(pending) - counts["settled"] - counts["already_settled"] - counts["canceled"]
    incomplete = (overdue_after_apply or through < today - timedelta(days=1)
                  or counts["write_rejected"] or counts["settled_conflict"])
    return {
        "backend": "canonical_postgres", "coverage_start": start.isoformat(),
        "results_through": latest.isoformat() if latest else None,
        "results_confirmed_through": through.isoformat() if through >= start else None,
        "reconciliation_queue_unresolved": unresolved, "days_checked": len(days) - len(unavailable),
        "days_unavailable": unavailable, "reconciliation_counts": dict(Counter(states.values())),
        "pending": len(pending), "pending_remaining": remaining,
        "pending_overdue": overdue, "stuck": overdue_after_apply,
        "settled": counts["settled"],
        "eligible": sum(counts[state] for state in ("settled", "would_settle", "write_rejected", "already_settled")),
        "prediction_outcomes": outcomes, "prediction_counts": dict(counts),
        "incomplete": bool(incomplete),
    }
