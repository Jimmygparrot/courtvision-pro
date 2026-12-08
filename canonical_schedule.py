"""Official NBA schedule ingestion and conservative ESPN identity linking."""

import json
import re
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta

import pandas as pd
import requests
from nba_api.stats.static import teams

import espn_results

NBA_SCHEDULE_URL = "https://cdn.nba.com/static/json/staticData/scheduleLeagueV2_1.json"
NBA_LIVE_URL = "https://cdn.nba.com/static/json/liveData/scoreboard/todaysScoreboard_00.json"
NBA_GAMES_URL = "https://www.nba.com/games"
NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
NBA_TEAMS = {str(team["id"]): team for team in teams.get_teams()}
OFFICIAL_COLUMN = "nba_source"
MAPPING_COLUMN = "espn_event_id"
STATUSES = {"scheduled", "live", "final", "postponed", "canceled", "unknown"}
REQUIRED = [
    "gameId", "gameDateTimeUTC", "gameStatus",
    "homeTeam_teamId", "homeTeam_teamCity", "homeTeam_teamName",
    "awayTeam_teamId", "awayTeam_teamCity", "awayTeam_teamName",
]
EXTRA = [OFFICIAL_COLUMN, MAPPING_COLUMN, "home_score", "away_score"]
MATCH_TOLERANCE = timedelta(minutes=45)


def fetch_json(url):
    response = requests.get(url, timeout=(5, 10))
    response.raise_for_status()
    return response.json()


def fetch_games_page(day):
    response = requests.get(
        NBA_GAMES_URL, params={"date": day.isoformat()}, timeout=(5, 10),
        headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.nba.com/"},
    )
    response.raise_for_status()
    return response.text


def page_scoreboard(html, day, season):
    """Read and validate the NBA's structured scoreboard for one requested date."""
    match = NEXT_DATA.search(html)
    if match is None:
        raise ValueError("NBA games page has no structured scoreboard data")
    props = json.loads(match[1])["props"]["pageProps"]
    key = day.isoformat()
    counts = props["allGamesInCurrentYear"][str(day.year)]
    if props["hasError"] is not False or props["selectedDate"] != key or key not in counts:
        raise ValueError("NBA games page does not confirm the requested date")
    records = {}
    for module in props["gameCardFeed"]["modules"]:
        for card in module.get("cards", []):
            game = card.get("cardData", {})
            if not isinstance(game, dict) or "gameId" not in game:
                continue
            game = {**game, "gameTimeUTC": game["gameTimeUtc"]}
            row = official_game(game, "nba_games_page", season)
            game_id = row["gameId"]
            game_day = pd.Timestamp(row["gameDateTimeUTC"]).tz_convert("America/New_York").date()
            if game_day != day or (game_id in records and records[game_id] != game):
                raise ValueError(f"Inconsistent NBA games page record for {game_id}")
            records[game_id] = game
    count = counts[key]
    if type(count) is not int or count < 0 or len(records) != count:
        raise ValueError("NBA game cards do not match the published game count")
    return records


def page_games(html, day, season):
    return {
        game_id: official_game(game, "nba_games_page", season)
        for game_id, game in page_scoreboard(html, day, season).items()
    }


def fallback_schedule(days, season, fetch):
    def read(day):
        try:
            return page_games(fetch(day), day, season), None
        except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError) as error:
            return {}, f"NBA games page {day} unavailable ({type(error).__name__})"

    records, warnings = {}, []
    with ThreadPoolExecutor(max_workers=4) as pool:
        for games, warning in pool.map(read, days):
            if warning:
                warnings.append(warning)
            else:
                records = merge_official(records.values(), games)
    return records, warnings


def status_for(game):
    text = str(game.get("gameStatusText", "")).casefold()
    if "postpon" in text or "suspend" in text:
        return "postponed"
    if "cancel" in text:
        return "canceled"
    if "tbd" in text or "to be determined" in text or "delay" in text:
        return "unknown"
    return {"1": "scheduled", "2": "live", "3": "final"}.get(
        str(game.get("gameStatus")), "unknown"
    )


def official_game(game, source, season=None):
    game_id = str(game["gameId"])
    if re.fullmatch(r"00[1-6][0-9]{7}", game_id) is None:
        raise ValueError(f"Invalid official NBA game ID: {game_id!r}")
    if season is not None and game_id[3:5] != season[2:4]:
        raise ValueError(f"NBA game {game_id} belongs to another season")
    status = status_for(game)
    stamp = pd.Timestamp(game.get("gameDateTimeUTC") or game.get("gameTimeUTC"))
    if not pd.isna(stamp) and stamp.tzinfo is None:
        raise ValueError(f"NBA game {game_id} has a timezone-naive tipoff")
    row = {
        "gameId": game_id,
        "gameDateTimeUTC": "" if pd.isna(stamp) else stamp.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
        "gameStatus": status,
        OFFICIAL_COLUMN: source,
        "home_score": "",
        "away_score": "",
    }
    for side in ("home", "away"):
        participant = game[f"{side}Team"]
        team_id = str(participant.get("teamId") or 0)
        if team_id != "0" and team_id not in NBA_TEAMS:
            raise ValueError(f"NBA game {game_id} has an invalid {side} team")
        team = NBA_TEAMS.get(team_id, {})
        row.update({
            f"{side}Team_teamId": team_id,
            f"{side}Team_teamCity": team.get("city", ""),
            f"{side}Team_teamName": team.get("nickname", ""),
        })
        score = str(participant.get("score"))
        if status == "final" and score.isdigit():
            row[f"{side}_score"] = score
    home, away = pairing(row)
    if home == away and home != "0":
        raise ValueError(f"NBA game {game_id} lists the same team twice")
    if (home == "0" or away == "0" or pd.isna(stamp)) and status in {"scheduled", "live", "final"}:
        if status != "scheduled":
            raise ValueError(f"NBA game {game_id} lacks active game identity")
        row["gameStatus"] = "unknown"
    return row


def pairing(row):
    return str(row["homeTeam_teamId"]), str(row["awayTeam_teamId"])


def official_rows(payload, season):
    schedule = payload["leagueSchedule"]
    if str(schedule["seasonYear"]) != season:
        raise ValueError(f"NBA schedule season is {schedule['seasonYear']!r}, expected {season}")
    rows = {}
    for day in schedule["gameDates"]:
        for game in day["games"]:
            row = official_game(game, "nba_schedule", season)
            game_id = row["gameId"]
            if game_id in rows and rows[game_id] != row:
                raise ValueError(f"Conflicting NBA schedule rows for {game_id}")
            rows[game_id] = row
    if not rows:
        raise ValueError("NBA schedule contains no games")
    return rows


def merge_official(saved, observations):
    """Preserve stable identities, mappings and evidence from terminal games."""
    records = {}
    for row in saved:
        game_id = espn_results._normalize_game_id(row["gameId"])
        if not re.fullmatch(r"[0-9]{10}", game_id) or game_id in records:
            raise ValueError(f"Invalid or duplicate saved game ID: {game_id!r}")
        records[game_id] = {**row, "gameId": game_id}
    for game_id, row in observations.items():
        previous = records.get(game_id)
        if previous is not None:
            before = pairing(previous)
            after = pairing(row)
            if any(old in NBA_TEAMS and new in NBA_TEAMS and old != new
                   for old, new in zip(before, after)):
                raise ValueError(f"NBA game {game_id} changed a verified participant")
            if any(old in NBA_TEAMS and new not in NBA_TEAMS for old, new in zip(before, after)):
                continue
            prior_status = str(previous["gameStatus"])
            next_status = row["gameStatus"]
            if prior_status == "final" and next_status != "final":
                continue
            if prior_status in {"live", "canceled"} and next_status in {"scheduled", "unknown"}:
                continue
            if (prior_status == next_status == "final" and previous.get("home_score")
                    and previous.get("away_score") and not (row["home_score"] and row["away_score"])):
                row = {**row, "home_score": previous["home_score"], "away_score": previous["away_score"]}
            if not row["gameDateTimeUTC"]:
                row = {**row, "gameDateTimeUTC": previous["gameDateTimeUTC"]}
            if (prior_status == "postponed" and next_status == "scheduled"
                    and row["gameDateTimeUTC"] == previous["gameDateTimeUTC"]):
                continue
        records[game_id] = {**(previous or {}), **row}
    return records


def link_espn(records, events):
    """Link only mutually unique official pairings with compatible UTC tipoffs."""
    by_pair = defaultdict(list)
    prior = {}
    for row in records.values():
        event_id = row.get(MAPPING_COLUMN)
        if event_id:
            if event_id in prior:
                raise ValueError(f"Duplicate saved ESPN event ID: {event_id}")
            prior[event_id] = row
        if row.get(OFFICIAL_COLUMN) and all(team in NBA_TEAMS for team in pairing(row)):
            by_pair[pairing(row)].append(row)
    candidates = {}
    reverse = defaultdict(list)
    for event_id, event in events.items():
        if not event.get("provider_id") or pd.isna(event["start_utc"]):
            continue
        mapped = prior.get(event_id)
        if mapped is not None:
            if pairing(mapped) != event["key"]:
                raise ValueError(f"ESPN event {event_id} changed its verified participants")
            continue
        matches = [
            row for row in by_pair[event["key"]]
            if row["gameDateTimeUTC"] and abs(
                pd.Timestamp(row["gameDateTimeUTC"]) - event["start_utc"]
            ) <= MATCH_TOLERANCE
        ]
        candidates[event_id] = matches
        for row in matches:
            reverse[row["gameId"]].append(event_id)
    for event_id, matches in candidates.items():
        if (len(matches) == 1 and len(reverse[matches[0]["gameId"]]) == 1
                and not matches[0].get(MAPPING_COLUMN)):
            matches[0][MAPPING_COLUMN] = event_id
    mapped_ids = {row.get(MAPPING_COLUMN) for row in records.values()}
    return [
        {"event_id": event_id, "game": event["label"], "date": event["date"].isoformat(),
         "reason": "ambiguous official candidates" if candidates.get(event_id) else "no verified official game"}
        for event_id, event in events.items()
        if event_id not in mapped_ids
        and event["status"] not in espn_results.NOT_PLAYED_STATUSES
    ]


def apply_live_snapshot(board, today, season, observations):
    if date.fromisoformat(board["gameDate"]) != today:
        raise ValueError("NBA live scoreboard is for another date")
    updates = {}
    if not isinstance(board["games"], list):
        raise ValueError("NBA live scoreboard has no games list")
    for game in board["games"]:
        row = official_game(game, "nba_live", season)
        game_id = row["gameId"]
        if game_id in updates:
            raise ValueError(f"NBA live scoreboard duplicated {game_id}")
        updates[game_id] = row
    return merge_official(observations.values(), updates)


def upsert_postgres(connection, records):
    """Publish verified rows with one owner-managed transaction."""
    with connection.transaction(), connection.cursor() as cursor:
        cursor.executemany(
            """
            INSERT INTO public.nba_games (
                game_id, tipoff_utc, status, home_team_id, away_team_id,
                nba_source, espn_event_id, home_score, away_score
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (game_id) DO UPDATE SET
                tipoff_utc = COALESCE(EXCLUDED.tipoff_utc, nba_games.tipoff_utc),
                status = EXCLUDED.status,
                home_team_id = COALESCE(EXCLUDED.home_team_id, nba_games.home_team_id),
                away_team_id = COALESCE(EXCLUDED.away_team_id, nba_games.away_team_id),
                nba_source = EXCLUDED.nba_source,
                espn_event_id = COALESCE(EXCLUDED.espn_event_id, nba_games.espn_event_id),
                home_score = COALESCE(EXCLUDED.home_score, nba_games.home_score),
                away_score = COALESCE(EXCLUDED.away_score, nba_games.away_score)
            WHERE (nba_games.home_team_id IS NULL OR EXCLUDED.home_team_id = nba_games.home_team_id)
              AND (nba_games.away_team_id IS NULL OR EXCLUDED.away_team_id = nba_games.away_team_id)
              AND (nba_games.espn_event_id IS NULL OR EXCLUDED.espn_event_id IS NULL
                   OR EXCLUDED.espn_event_id = nba_games.espn_event_id)
              AND (nba_games.status <> 'final' OR EXCLUDED.status = 'final')
              AND (nba_games.status NOT IN ('live', 'canceled') OR
                   EXCLUDED.status NOT IN ('scheduled', 'unknown'))
              AND (nba_games.status <> 'postponed' OR EXCLUDED.status <> 'scheduled'
                   OR EXCLUDED.tipoff_utc IS DISTINCT FROM nba_games.tipoff_utc)
            """,
            (
                (row["gameId"], row["gameDateTimeUTC"] or None, row["gameStatus"],
                 *(team if team in NBA_TEAMS else None for team in pairing(row)),
                 row[OFFICIAL_COLUMN], row.get(MAPPING_COLUMN) or None,
                 row["home_score"] or None, row["away_score"] or None)
                for row in records if row.get(OFFICIAL_COLUMN)
            ),
        )
