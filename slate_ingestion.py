"""Bounded NBA slate verification, publication and historical progress."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo
import os

from psycopg import Error
from psycopg.types.json import Jsonb
import requests

import canonical_schedule as canonical
import espn_results
import worker_safety

EASTERN = ZoneInfo("America/New_York")
MAX_DAYS = 32
PUBLICATION_MAX_AGE = timedelta(minutes=10)
READY_SQL = """
    SELECT game_date, ready, verified_at, board, reason, state
    FROM public.nba_schedule_readiness WHERE game_date=%s
"""


def coordinated_enabled():
    return os.environ.get("COURTVISION_COORDINATED_WORKERS", "").lower() == "true"


def installed(connection):
    with connection.transaction():
        return connection.execute(
            "SELECT to_regclass('public.nba_schedule_readiness') IS NOT NULL AS installed"
        ).fetchone()["installed"]


def acquire_cycle(connection):
    return connection.execute(
        "SELECT pg_try_advisory_xact_lock(hashtextextended('courtvision:worker-cycle',0)) AS locked"
    ).fetchone()["locked"]


@contextmanager
def worker_lock(connection, connect, apply):
    if not apply or not installed(connection):
        yield
        return
    with connect() as lock, lock.transaction():
        if not acquire_cycle(lock):
            raise ValueError("A coordinated database writer is already running")
        lock.execute("SET LOCAL idle_in_transaction_session_timeout='16min'")
        with worker_safety.lease(lock):
            yield


def verified_inventory(connection, first, last):
    """Use only source-attested identities. Database observations supersede file snapshots."""
    from pathlib import Path
    import csv
    from nba_stats import CURRENT_SEASON
    import pandas as pd

    records = {}
    path = Path(__file__).parent / "data" / f"nba_schedule_{CURRENT_SEASON}.csv"
    if path.exists():
        with path.open(encoding="utf-8-sig", newline="") as stream:
            records = canonical.merge_official([
                row for row in csv.DictReader(stream)
                if row.get("nba_source") in {"nba_schedule", "nba_live", "nba_games_page"}
                and row.get("gameDateTimeUTC")
            ], {})
    for row in connection.execute("""
        SELECT game_id AS "gameId", tipoff_utc AS "gameDateTimeUTC", status AS "gameStatus",
               home_team_id AS "homeTeam_teamId", away_team_id AS "awayTeam_teamId",
               nba_source, espn_event_id, home_score, away_score FROM public.nba_games
    """).fetchall():
        records[row["gameId"]] = row
    days = {}
    for key, row in records.items():
        if not row["gameDateTimeUTC"]:
            continue
        stamp = pd.Timestamp(row["gameDateTimeUTC"]).tz_convert(EASTERN)
        if first <= stamp.date() <= last:
            row["gameDateTimeUTC"] = stamp.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ")
            days.setdefault(stamp.date(), {})[key] = row
    return days


def espn_receipt(day, rows, events):
    """Keep NBA identity and score provenance separate from ESPN's live status."""
    import pandas as pd
    from reviewed_finals import reviewed_delay
    by_id = {e["id"]: e for e in events}
    if (len(by_id) != len(events) or len(events) != len(rows)
            or len({e["key"] for e in events}) != len(events)
            or any(not e["provider_id"] or e["date"] != day for e in events)
            or canonical.link_espn(rows, by_id)):
        raise ValueError("Ambiguous slate")
    board = {}
    for key, row in rows.items():
        event = by_id[row["espn_event_id"]]
        home, away = canonical.pairing(row)
        stamp = pd.Timestamp(row["gameDateTimeUTC"])
        if (event["key"] != (home, away) or (
                stamp != event["start_utc"] and not reviewed_delay(
                    key, stamp, home, away, row["gameStatus"], row.get("home_score"),
                    row.get("away_score"), event))
                or stamp.tz_convert(EASTERN).date() != day):
            raise ValueError("Conflicting identity or tipoff")
        status = {"STATUS_SCHEDULED": 1, "STATUS_IN_PROGRESS": 2, "STATUS_HALFTIME": 2,
                  "STATUS_FINAL": 3}[event["status"]]
        if row["gameStatus"] not in {1: {"scheduled"}, 2: {"scheduled", "live"},
                                     3: {"scheduled", "live", "final"}}[status]:
            raise ValueError("Conflicting status")
        if status == 3 and any(row.get(side + "_score") not in (None, "")
                               and int(row[side + "_score"]) != event[side]["score"]
                               for side in ("home", "away")):
            raise ValueError("Conflicting scores")
        board[key] = {"gameId": key, "gameDateTimeUTC": row["gameDateTimeUTC"],
                      "gameStatus": status, "espn_event_id": event["id"],
                      "homeTeam": {"teamId": home}, "awayTeam": {"teamId": away}}
        canonical.official_game(board[key], row["nba_source"])
        row["gameStatus"] = canonical.status_for(board[key])
    return (board, rows), "verified_espn_slate"


def read_day(day, nba_fetch, espn_fetch, saved=None):
    try:
        payload = espn_fetch(day)
    except (requests.RequestException, espn_results.EspnUnavailable):
        payload = None
    if payload is not None:
        try:
            events, rejected = espn_results._parse_events(payload, espn_results._team_lookup(), day)
            if (rejected or any(e["date"] != day for e in events)
                    or len({e["id"] for e in events}) != len(events)):
                raise ValueError("Invalid events")
            if saved and events and len(events) <= len(saved):
                return espn_receipt(day, {k: v.copy() for k, v in saved.items()}, events)
            if saved is not None and events and len({e["key"] for e in events}) != len(events):
                raise ValueError("Duplicate participants")
        except (AttributeError, KeyError, TypeError, ValueError):
            return None, "quarantined_espn_conflict"

    try:
        board = canonical.page_scoreboard(nba_fetch(day), day, None)
        rows = {key: canonical.official_game(game, "nba_games_page") for key, game in board.items()}
        if any(row["gameStatus"] == "unknown" or "0" in canonical.pairing(row) for row in rows.values()):
            return None, "unresolved_nba_identity"
    except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError):
        if payload is not None and events:
            return None, "quarantined_unmatched_espn"
        return None, "unconfirmed_nba_date"
    try:
        if payload is None or not isinstance(payload.get("events"), list):
            raise ValueError("Missing ESPN event feed")
        by_id = {event["id"]: event for event in events}
        if saved is not None and events and rows:
            try:
                combined = canonical.merge_official((saved or {}).values(), rows)
                return espn_receipt(day, combined, events)
            except (KeyError, TypeError, ValueError):
                return None, "quarantined_espn_conflict"
        unmapped = canonical.link_espn(rows, by_id)
    except (espn_results.EspnUnavailable, AttributeError, KeyError, TypeError, ValueError):
        if not rows:
            return None, "no_game_date_not_corroborated"
        return (board, rows), "nba_verified_espn_unavailable"
    if not rows and (events or saved):
        return None, "no_game_date_disputed"
    if unmapped:
        return (board, rows), "verified_nba_slate_unmapped_espn"
    return (board, rows), "verified_nba_slate" if rows else "confirmed_no_games"


def note_day(connection, day, observed_at, receipt, reason):
    worker_safety.check_lease()
    board, rows = receipt if receipt is not None else (None, {})
    identities = {
        key: [row["gameDateTimeUTC"], *canonical.pairing(row)] for key, row in rows.items()
    }
    with connection.transaction():
        connection.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s,0))",
                           (f"courtvision:slate:{day}",))
        existing = connection.execute(
            "SELECT attempted_at FROM public.nba_schedule_days WHERE game_date=%s", (day,),
        ).fetchone()
        if existing and existing["attempted_at"] > observed_at:
            return
        if rows:
            canonical.upsert_postgres(connection, rows.values())
        connection.execute(
            """
            INSERT INTO public.nba_schedule_days
                (game_date,et_start,et_end,attempted_at,verified_at,state,reason,board,identities)
            VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)
            ON CONFLICT (game_date) DO UPDATE SET attempted_at=EXCLUDED.attempted_at,
                et_start=EXCLUDED.et_start,et_end=EXCLUDED.et_end,
                verified_at=COALESCE(EXCLUDED.verified_at,nba_schedule_days.verified_at),
                state=EXCLUDED.state,reason=EXCLUDED.reason,
                board=COALESCE(EXCLUDED.board,nba_schedule_days.board),
                identities=COALESCE(EXCLUDED.identities,nba_schedule_days.identities)
            """,
            (day, datetime.combine(day, time.min, EASTERN),
             datetime.combine(day + timedelta(days=1), time.min, EASTERN),
             observed_at, observed_at if receipt is not None else None,
             "verified" if receipt is not None else "unverified", reason,
             Jsonb(board) if receipt is not None else None,
             Jsonb(identities) if receipt is not None else None),
        )


def backfill(connection, first, last, apply=False, *, limit=8, refresh=False,
             refresh_recent=0, nba_fetch=canonical.fetch_games_page,
             espn_fetch=espn_results.fetch_scoreboard):
    if (first > last or (last - first).days > 1095 or not 1 <= limit <= MAX_DAYS
            or not 0 <= refresh_recent <= limit):
        raise ValueError("Invalid schedule date range or request limit")
    connection.autocommit = True
    inventory = connection.execute(
        """
        SELECT x.day::date AS game_date, r.ready, r.attempted_at, r.reason
        FROM generate_series(%s::timestamp,%s::timestamp,interval '1 day') AS x(day)
        LEFT JOIN public.nba_schedule_readiness r ON r.game_date=x.day::date
        ORDER BY r.attempted_at NULLS FIRST,x.day
        """, (first, last),
    ).fetchall()
    recent = {last - timedelta(days=offset) for offset in range(refresh_recent)
              if last - timedelta(days=offset) >= first}
    days = sorted(recent, reverse=True)
    retry_reasons = {"nba_verified_espn_unavailable", "verified_nba_slate_unmapped_espn"}
    days.extend(
        row["game_date"] for row in inventory
        if row["game_date"] not in recent
        and (refresh or not row["ready"] or row["reason"] in retry_reasons)
    )
    days = days[:limit]
    observed_at = connection.execute("SELECT clock_timestamp() AS stamp").fetchone()["stamp"]

    inventory_by_day = verified_inventory(connection, first, last)

    def fetch(day):
        return read_day(day, nba_fetch, espn_fetch, inventory_by_day.get(day, {}))

    outcomes = {}
    with ThreadPoolExecutor(max_workers=min(4, limit)) as pool:
        for day, (receipt, reason) in zip(days, pool.map(fetch, days)):
            if apply:
                try:
                    note_day(connection, day, observed_at, receipt, reason)
                except Error:
                    reason = "canonical_publication_conflict"
                    note_day(connection, day, observed_at, None, reason)
            outcomes[day.isoformat()] = reason
    ready = connection.execute(
        "SELECT game_date FROM public.nba_schedule_readiness WHERE ready AND game_date BETWEEN %s AND %s",
        (first, last),
    ).fetchall()
    available = {row["game_date"] for row in ready}
    through = first - timedelta(days=1)
    while through < last and through + timedelta(days=1) in available:
        through += timedelta(days=1)
    return {"verified_days": len(available), "unverified_days": len(inventory) - len(available),
            "verified_through": through.isoformat() if through >= first else None,
            "attempts": outcomes}
