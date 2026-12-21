"""Scheduled, revision-aware publication of box scores and player coverage."""

from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone
import hashlib
import json
import os
from uuid import uuid4
from zoneinfo import ZoneInfo

import pandas as pd
import worker_safety
import sdv_boxes
import requests
from psycopg.types.json import Jsonb

from canonical_schedule import NBA_TEAMS
from player_box_scores import BoxScoreError, fetch_box, verify_box

EASTERN = ZoneInfo("America/New_York")
MAX_SAMPLE_AGE = timedelta(hours=12)
BATCH_SIZE = 32
FETCH_WORKERS = 4
RETRY_DELAY = timedelta(hours=1)
CLAIM_DURATION = timedelta(minutes=10)


def enabled():
    return os.environ.get("COURTVISION_VERIFIED_PLAYER_STATS", "").lower() == "true"


def boundary(day):
    return datetime.combine(day, time.min, EASTERN)


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def sample_revision(sample):
    return digest([(line["game_id"], line["content_hash"]) for line in sample])


CANONICAL_FIELDS = ("home_team_id", "away_team_id", "home_score", "away_score", "disputed")


def canonical_key(game):
    return digest([game["tipoff_utc"].astimezone(timezone.utc).isoformat(),
                   *(game[field] for field in CANONICAL_FIELDS)])


def expected_games(connection, season, start, today):
    games = connection.execute(
        """
        SELECT g.*, b.state, b.source, b.content_hash, b.next_check_at, b.claim_until, b.canonical_key
        FROM public.nba_expected_player_boxes g
        LEFT JOIN public.nba_player_boxes b USING (game_id)
        WHERE substring(g.game_id, 4, 2) = %s AND g.tipoff_utc >= %s AND g.tipoff_utc < %s
        ORDER BY g.tipoff_utc, g.game_id
        """, (season[2:4], boundary(start), boundary(today + timedelta(days=1))),
    ).fetchall()
    for game in games:
        game["game_date"] = game["tipoff_utc"].astimezone(EASTERN).date()
        game["identity_changed"] = game["state"] == "verified" and game["canonical_key"] != canonical_key(game)
        if game["identity_changed"]:
            game.update(state="pending", next_check_at=None)
    return games


def planned_games(games, now, limit, recheck_from=None):
    due = [
        game for game in games
        if not (game["claim_until"] and game["claim_until"] > now)
        and (not game["next_check_at"] or game["next_check_at"] <= now
             or (recheck_from and game["game_date"] >= recheck_from))
    ]
    corrections = sorted(
        (game for game in due if game["state"] == "verified"),
        key=lambda game: (game["next_check_at"] or now, game["game_id"]),
    )
    gaps = [game for game in due if game["state"] != "verified"]
    # Reserve some capacity for corrections and some for both ends of backlog.
    reserved = min(len(corrections), max(1, limit // 4)) if gaps else limit
    head = limit - reserved
    ordered_gaps = gaps[-((head + 1) // 2):][::-1] if head else []
    used = {game["game_id"] for game in ordered_gaps}
    ordered_gaps.extend(game for game in gaps if game["game_id"] not in used)
    return (ordered_gaps[:head] + corrections)[:limit]


CLAIM_SQL = """
    INSERT INTO public.nba_player_boxes (game_id, state, claim_token, claim_until)
    VALUES (%s, 'pending', %s, %s)
    ON CONFLICT (game_id) DO UPDATE SET
        claim_token = EXCLUDED.claim_token, claim_until = EXCLUDED.claim_until
    WHERE (nba_player_boxes.claim_until IS NULL OR nba_player_boxes.claim_until <= %s)
      AND (%s OR nba_player_boxes.next_check_at IS NULL OR nba_player_boxes.next_check_at <= %s)
    RETURNING game_id
"""


def claim(connection, game, now, recheck_from):
    worker_safety.check_lease()
    token = uuid4()
    force = game["identity_changed"] or (recheck_from is not None and game["game_date"] >= recheck_from)
    row = connection.execute(
        CLAIM_SQL, (game["game_id"], token, now + CLAIM_DURATION, now, force, now),
    ).fetchone()
    return token if row else None


def checked_box(game, fetch):
    if game["disputed"]:
        return None, None, "Canonical result is disputed"
    try:
        payload, source = fetch(game)
        if not isinstance(source, str) or not source.strip():
            raise BoxScoreError("The official box source is unidentified")
        return verify_box(game, payload), source, None
    except BoxScoreError as error:
        return None, None, str(error)
    except (requests.RequestException, KeyError, TypeError, ValueError) as error:
        return None, None, f"Official NBA box unavailable ({type(error).__name__})"


def verified_rotation(game, logs):
    """Use a complete official box when the bulk feed cannot prove a rotation."""
    if game["disputed"] or None in (game["home_score"], game["away_score"]):
        return None, None, "Undisputed canonical scores required"
    try:
        return sdv_boxes.rotation(game, logs)
    except (KeyError, TypeError, ValueError):
        pass

    def official(final):
        payload, source = fetch_box(final)
        if not isinstance(payload, dict) or not isinstance(payload.get("gameTimeUTC"), str):
            raise BoxScoreError("Missing official box tipoff")
        tip = datetime.fromisoformat(payload["gameTimeUTC"].replace("Z", "+00:00"))
        if tip.tzinfo is None or tip != final["tipoff_utc"]:
            raise BoxScoreError("Official box tipoff mismatch")
        return payload, source

    return checked_box(game, official)


def publish_box(connection, game, token, result, now):
    worker_safety.check_lease()
    lines, source, error = result
    game_id = game["game_id"]
    with connection.transaction():
        current = connection.execute(
            "SELECT content_hash FROM public.nba_player_boxes WHERE game_id=%s AND claim_token=%s FOR UPDATE",
            (game_id, token),
        ).fetchone()
        if current is None:
            return "claim_lost"
        latest = connection.execute(
            "SELECT * FROM public.nba_expected_player_boxes WHERE game_id=%s", (game_id,),
        ).fetchone()
        if not latest or canonical_key(latest) != canonical_key(game):
            error = "Canonical result changed during verification"
        if error:
            connection.execute(
                """
                UPDATE public.nba_player_boxes
                SET state='unavailable', checked_at=%s, next_check_at=%s, last_error=%s,
                    claim_token=NULL, claim_until=NULL WHERE game_id=%s
                """, (now, now + RETRY_DELAY, error, game_id),
            )
            return "unavailable"
        revision = digest(lines)
        changed = current["content_hash"] != revision
        if changed:
            # Replace the entire rotation in one transaction. This also removes
            # a wrongly credited appearance if the official box was revised.
            connection.execute("DELETE FROM public.nba_player_game_lines WHERE game_id=%s", (game_id,))
            with connection.cursor() as cursor:
                cursor.executemany(
                    """
                    INSERT INTO public.nba_player_game_lines
                    (game_id,player_id,team_id,disposition,reason,seconds,stats)
                    VALUES (%s,%s,%s,%s,%s,%s,%s)
                    """,
                    [(game_id, p["player_id"], p["team_id"], p["disposition"], p["reason"],
                      p["seconds"], Jsonb(p["stats"])) for p in lines],
                )
        age = now - game["tipoff_utc"]
        interval = (timedelta(hours=12) if age < timedelta(days=4)
                    else timedelta(days=7) if age < timedelta(days=31) else timedelta(days=30))
        connection.execute(
            """
            UPDATE public.nba_player_boxes SET state='verified', source=%s, content_hash=%s, canonical_key=%s,
                checked_at=%s, verified_at=%s, next_check_at=%s, last_error=NULL,
                claim_token=NULL, claim_until=NULL WHERE game_id=%s
            """, (source, revision, canonical_key(game), now, now, now + interval, game_id),
        )
        return ("backfilled" if current["content_hash"] is None else "corrected") if changed else "unchanged"


SAMPLE_SQL = """
    SELECT p.*, b.content_hash, b.source, b.verified_at AS box_verified_at, g.tipoff_utc, g.home_team_id, g.away_team_id,
           g.home_score, g.away_score
    FROM public.nba_player_game_lines p
    JOIN public.nba_player_boxes b USING (game_id)
    JOIN public.nba_expected_player_boxes g USING (game_id)
    WHERE p.disposition = 'played' AND p.team_id IN (g.home_team_id, g.away_team_id)
      AND substring(g.game_id,4,2) = %s
      AND g.tipoff_utc >= %s AND g.tipoff_utc < %s
"""

COVERAGE_INSERT = """
    INSERT INTO public.nba_player_coverage
    (season, player_id, sample_start, verified_through, checked_at, last_verified_at,
     sample_games, expected_boxes, missing_boxes, uncovered_days, latest_appearance, sources, revision, ready)
    VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
    ON CONFLICT (season, player_id) DO UPDATE SET
      sample_start=EXCLUDED.sample_start, verified_through=EXCLUDED.verified_through,
      checked_at=EXCLUDED.checked_at, last_verified_at=COALESCE(EXCLUDED.last_verified_at,nba_player_coverage.last_verified_at),
      sample_games=EXCLUDED.sample_games, expected_boxes=EXCLUDED.expected_boxes,
      missing_boxes=EXCLUDED.missing_boxes, uncovered_days=EXCLUDED.uncovered_days,
      latest_appearance=EXCLUDED.latest_appearance, sources=EXCLUDED.sources,
      revision=EXCLUDED.revision, ready=EXCLUDED.ready
    WHERE nba_player_coverage.checked_at <= EXCLUDED.checked_at
"""


def covered_days(connection, season, start, today):
    days = {row["game_date"] for row in connection.execute(
        "SELECT game_date FROM public.nba_player_verified_days WHERE game_date >= %s AND game_date < %s",
        (start, today),
    ).fetchall()}
    gaps = connection.execute(
        """
        SELECT tipoff_utc FROM public.nba_player_schedule_gaps
        WHERE substring(game_id,4,2)=%s AND tipoff_utc >= %s AND tipoff_utc < %s
        """, (season[2:4], boundary(start), boundary(today)),
    ).fetchall()
    return days - {gap["tipoff_utc"].astimezone(EASTERN).date() for gap in gaps}


def zero_duration_days(connection, season, start, end):
    # No projection policy exists for an appearance without elapsed time.
    # Hold only that player's affected windows, including cross-team samples.
    rows = connection.execute("""
        SELECT p.player_id, max(g.tipoff_utc) AS latest
        FROM public.nba_player_game_lines p
        JOIN public.nba_expected_player_boxes g USING (game_id)
        WHERE p.disposition='zero_duration' AND substring(g.game_id,4,2)=%s
          AND g.tipoff_utc >= %s AND g.tipoff_utc < %s
        GROUP BY p.player_id
    """, (season[2:4], boundary(start), boundary(end))).fetchall()
    return {r["player_id"]: r["latest"].astimezone(EASTERN).date() for r in rows}


def publish_coverage(connection, season, start, today, now, player_ids):
    worker_safety.check_lease()
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        games = expected_games(connection, season, start, today)
        days = covered_days(connection, season, start, today)
        scope = [start + timedelta(days=i) for i in range((today - start).days)]
        lacking = defaultdict(int)
        for game in games:
            if game["state"] != "verified" or game["disputed"]:
                lacking[game["game_date"]] += 1
        rows = connection.execute(
            SAMPLE_SQL + " ORDER BY g.tipoff_utc DESC, g.game_id DESC",
            (season[2:4], boundary(start), boundary(today + timedelta(days=1))),
        ).fetchall()
        samples = defaultdict(list)
        for row in rows:
            if len(samples[row["player_id"]]) < 20:
                samples[row["player_id"]].append(row)
        player_ids = set(player_ids) | set(samples)
        held = zero_duration_days(connection, season, start, today + timedelta(days=1))
        windows = {}
        records = []
        for player_id in sorted(player_ids):
            sample = samples[player_id]
            sample_start = sample[-1]["tipoff_utc"].astimezone(EASTERN).date() if len(sample) == 20 else start
            if sample_start not in windows:
                relevant = [d for d in scope if d >= sample_start]
                uncovered = sum(d not in days for d in relevant)
                missing = sum(value for day, value in lacking.items() if day >= sample_start)
                window_games = [game for game in games if game["game_date"] >= sample_start]
                expected = len(window_games)
                sources = sorted({game["source"] for game in window_games if game["source"]})
                through = None
                for day in relevant:
                    if day not in days or lacking[day]:
                        break
                    through = day
                windows[sample_start] = (expected, missing, uncovered, through, sources)
            expected, missing, uncovered, through, sources = windows[sample_start]
            ready = (bool(sample) and not missing and not uncovered and through is not None
                     and (player_id not in held or held[player_id] < sample_start))
            records.append(
                (season, player_id, sample_start, through, now, now if ready else None,
                 len(sample), expected, missing, uncovered,
                 sample[0]["tipoff_utc"].astimezone(EASTERN).date() if sample else None,
                 sources, sample_revision(sample), ready)
            )
        with connection.cursor() as cursor:
            cursor.executemany(COVERAGE_INSERT, records)
        first_gap = next((d for d in scope if d not in days or lacking[d]), today)
        through = first_gap - timedelta(days=1)
        return {
            "verified_through": through.isoformat() if through >= start else None,
            "players_checked": len(records), "players_ready": sum(row[-1] for row in records),
            "missing_boxes": sum(lacking.values()), "unverified_days": sum(day not in days for day in scope),
        }


def run(connection, season, player_ids, apply=False, *, now=None, today=None, fetch=fetch_box,
        limit=BATCH_SIZE, recheck_from=None):
    now = now or datetime.now(timezone.utc)
    today = today or now.astimezone(EASTERN).date()
    if not 1 <= limit <= 100:
        raise ValueError("Box request limit must be between 1 and 100.")
    connection.autocommit = True
    config = connection.execute("SELECT coverage_start FROM public.nba_player_stats_config").fetchone()
    if not config or not config["coverage_start"] or config["coverage_start"] >= today:
        raise ValueError("Configure an audited player coverage start before the current date.")
    start = config["coverage_start"]
    games = expected_games(connection, season, start, today)
    planned = planned_games(games, now, limit, recheck_from)
    claims = [
        (game, claim(connection, game, now, recheck_from) if apply else None) for game in planned
    ]
    claims = [(game, token) for game, token in claims if token or not apply]
    outcomes = {}
    logs = {}
    if claims and fetch is None:
        try:
            logs = sdv_boxes.load(season, today)
        except (sdv_boxes.SourceError, OSError, ValueError, KeyError, TypeError):
            pass

    def check(game):
        if fetch is not None:
            return checked_box(game, fetch)
        return verified_rotation(game, logs)

    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        for (game, token), result in zip(claims, pool.map(check, (g for g, _ in claims))):
            outcomes[game["game_id"]] = (
                publish_box(connection, game, token, result, now) if apply else
                ("would_verify" if not result[-1] else "unavailable")
            )
    coverage = publish_coverage(connection, season, start, today, now, player_ids) if apply else {}
    return {"requests": sum(not game["disputed"] for game, _ in claims),
            "game_outcomes": outcomes, "coverage": coverage}


def read_sample(connection, player_id, season, now=None, *, pregame=False):
    now = now or datetime.now(timezone.utc)
    today = now.astimezone(EASTERN).date()
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        config = connection.execute("SELECT * FROM public.nba_player_stats_config").fetchone()
        metadata = connection.execute(
            "SELECT * FROM public.nba_player_coverage WHERE season=%s AND player_id=%s", (season, player_id),
        ).fetchone()
        if not config or not config["active"] or not metadata:
            frame = pd.DataFrame()
            frame.attrs.update(verification_backend="postgres", coverage_verified=False,
                               refresh_error="Verified player coverage has not been published.")
            return frame
        end = today if pregame else today + timedelta(days=1)
        start = config["coverage_start"] if pregame else metadata["sample_start"]
        sample = connection.execute(
            SAMPLE_SQL + " AND p.player_id=%s ORDER BY g.tipoff_utc DESC, g.game_id DESC LIMIT 20",
            (season[2:4], boundary(start), boundary(end), player_id),
        ).fetchall()
        if pregame and len(sample) == 20:
            start = sample[-1]["tipoff_utc"].astimezone(EASTERN).date()
        games = expected_games(connection, season, start, end - timedelta(days=1))
        missing = sum(game["disputed"] or game["state"] != "verified" for game in games)
        covered = covered_days(connection, season, start, today)
        uncovered = (today - start).days - len(covered)
        if pregame:
            # The current-day publication may include an appearance from today.
            # Recompute the prior-day sample and its coverage in this snapshot.
            verified_sample = bool(sample) and start < today and all(
                line["box_verified_at"] is not None and line["box_verified_at"] <= now for line in sample
            )
        else:
            verified_sample = (
                metadata["ready"] and metadata["verified_through"] >= today - timedelta(days=1)
                and sample_revision(sample) == metadata["revision"]
            )
        valid = (
            verified_sample and not missing and uncovered == 0
            and player_id not in zero_duration_days(connection, season, start, end)
            and timedelta(0) <= now - metadata["checked_at"] < MAX_SAMPLE_AGE
            and start >= config["coverage_start"]
            and (len(sample) == 20 or start == config["coverage_start"])
        )
    rows = []
    for line in sample:
        home = line["team_id"] == line["home_team_id"]
        rival = line["away_team_id"] if home else line["home_team_id"]
        own_abbr, other_abbr = (NBA_TEAMS[team]["abbreviation"] for team in (line["team_id"], rival))
        matchup = f"{own_abbr} {'vs.' if home else '@'} {other_abbr}"
        won = None
        if line["home_score"] is not None and line["away_score"] is not None:
            won = (line["home_score"] > line["away_score"]) == home
        rows.append({
            **line["stats"], "MIN": line["seconds"] / 60, "Player_ID": line["player_id"],
            "Game_ID": line["game_id"], "GAME_DATE": line["tipoff_utc"].astimezone(EASTERN).date(),
            "TEAM_ID": line["team_id"], "MATCHUP": matchup, "WL": None if won is None else "W" if won else "L",
        })
    frame = pd.DataFrame(rows)
    verified_at = (
        max(line["box_verified_at"] for line in sample) if pregame and valid
        else metadata["last_verified_at"] if not pregame else None
    )
    frame.attrs.update(
        verification_backend="postgres", coverage_verified=valid,
        refresh_error=None if valid else "Verified player coverage is incomplete or awaiting refresh.",
        verified_at=verified_at.isoformat() if verified_at else None,
        coverage_checked_at=metadata["checked_at"].isoformat(),
        coverage_through=(today - timedelta(days=1)).isoformat() if pregame and valid else (
            metadata["verified_through"].isoformat() if not pregame and metadata["verified_through"] else None
        ),
        coverage_start=start.isoformat(), missing_boxes=missing,
        expected_boxes=len(games), uncovered_days=uncovered,
        stats_sources=sorted({line["source"] for line in sample if line["source"]}) if pregame else metadata["sources"],
    )
    return frame


def read_player(player_id, season):
    import db

    try:
        with db.connect() as connection:
            return read_sample(connection, player_id, season)
    except (db.HistoryUnavailable, db.psycopg.Error):
        raise RuntimeError("The verified player statistics database is unavailable.") from None
