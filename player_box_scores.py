"""Verify complete official NBA box scores against canonical game identities."""

import json
import math
import re

import requests

from reviewed_finals import ZERO_REASON
from canonical_schedule import NBA_TEAMS, NEXT_DATA

SOURCE = "NBA.com final box score"
STAT_KEYS = {
    "PTS": "points", "REB": "reboundsTotal", "AST": "assists",
    "FGM": "fieldGoalsMade", "FGA": "fieldGoalsAttempted", "FG_PCT": "fieldGoalsPercentage",
    "FG3M": "threePointersMade", "FG3A": "threePointersAttempted",
    "FG3_PCT": "threePointersPercentage", "FTM": "freeThrowsMade",
    "FTA": "freeThrowsAttempted", "FT_PCT": "freeThrowsPercentage",
    "OREB": "reboundsOffensive", "DREB": "reboundsDefensive", "STL": "steals",
    "BLK": "blocks", "TOV": "turnovers", "PF": "foulsPersonal", "PLUS_MINUS": "plusMinusPoints",
}
PLAYED_STATS = ("PTS", "REB", "AST")


class BoxScoreError(ValueError):
    """The provider payload cannot be treated as a complete verified box."""


def fetch_box(game):
    away = NBA_TEAMS[game["away_team_id"]]["abbreviation"].lower()
    home = NBA_TEAMS[game["home_team_id"]]["abbreviation"].lower()
    url = f"https://www.nba.com/game/{away}-vs-{home}-{game['game_id']}/box-score"
    headers = {"User-Agent": "Mozilla/5.0", "Referer": "https://www.nba.com/"}
    try:
        response = requests.get(url, headers=headers, timeout=(5, 12))
    except (requests.ConnectionError, requests.Timeout):
        response = requests.get(url, headers=headers, timeout=(5, 12))
    response.raise_for_status()
    structured = NEXT_DATA.search(response.text)
    if not structured:
        raise BoxScoreError("The NBA page has no structured box score")
    return json.loads(structured[1])["props"]["pageProps"]["game"], SOURCE


def seconds(value):
    if not isinstance(value, str) or not value.strip():
        return 0.0
    # NBA.com occasionally rounds seconds to exactly 60 without carrying
    # into the minutes field. Normalize that representation before validation.
    if match := re.fullmatch(r"(\d+):([0-5]\d(?:\.\d+)?|60(?:\.0+)?)", value.strip()):
        return 60 * int(match[1]) + float(match[2])
    if match := re.fullmatch(r"PT(?:(\d+)M)?(\d+(?:\.\d+)?)S", value.strip()):
        return 60 * int(match[1] or 0) + float(match[2])
    raise BoxScoreError("The NBA box contains unreadable playing time")


def integer(value):
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).isdigit():
        raise BoxScoreError("The NBA box contains an invalid integer field")
    return int(value)


def player_line(player, team_id, inactive=False):
    player_id = integer(player["personId"])
    if not player_id:
        raise BoxScoreError("The NBA box contains an invalid player ID")
    details = player.get("statistics") or {}
    time = seconds(details.get("minutes"))
    reason = str(player.get("comment") or "").strip()
    if not time:
        if not inactive and not reason.upper().startswith(("DNP", "DND", "NWT", "INACTIVE")):
            raise BoxScoreError("The NBA box contains a player without minutes or a DNP designation")
        if any(details.get(STAT_KEYS[key], 0) not in (None, 0, "0") for key in PLAYED_STATS):
            raise BoxScoreError("An inactive line contains playing statistics")
        return {"player_id": player_id, "team_id": team_id, "disposition": "did_not_play",
                "reason": reason or "Listed inactive", "seconds": 0.0, "stats": {}}
    if inactive or reason.upper().startswith(("DNP", "DND", "NWT", "INACTIVE")):
        raise BoxScoreError("A played appearance has an incompatible roster status")
    stats = {}
    for key, name in STAT_KEYS.items():
        value = details.get(name)
        if value is None and key not in PLAYED_STATS:
            continue
        if key.endswith("_PCT") or key == "PLUS_MINUS":
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
                raise BoxScoreError("The NBA box contains an invalid secondary statistic")
            if key.endswith("_PCT") and not 0 <= value <= 1:
                raise BoxScoreError("The NBA box contains an invalid shooting percentage")
            stats[key] = value
        else:
            stats[key] = integer(value)
    return {"player_id": player_id, "team_id": team_id, "disposition": "played",
            "reason": "", "seconds": time, "stats": stats}


def official_line(game, payload, player, team_id):
    # Accept only the reviewed zero-clock appearance with an unchanged final box.
    stats = player.get("statistics")
    if (game["game_id"] == "0022600309" and team_id == "1610612740"
            and player.get("personId") == 201599 and player.get("comment") == ""
            and payload.get("gameTimeUTC") == "2026-11-29T23:00:00Z" and payload["period"] == 4
            and (game["home_team_id"], game["away_team_id"]) == ("1610612757", "1610612740")
            and (game["home_score"], game["away_score"]) == (112, 109)
            and isinstance(stats, dict) and stats.get("minutes") == "0:00"
            and set(stats) == {"minutes", *STAT_KEYS.values()}
            and all(type(stats[k]) in (int, float) and stats[k] == 0 for k in STAT_KEYS.values())):
        return dict(player_id=201599, team_id=team_id, disposition="zero_duration",
                    reason=ZERO_REASON, seconds=0.0, stats={})
    return player_line(player, team_id)


def verify_box(game, payload):
    """Require both full team rotations and exact final scoring totals."""
    if str(payload["gameId"]) != game["game_id"] or str(payload["gameStatus"]) != "3":
        raise BoxScoreError("The NBA box does not match the canonical final")
    period = integer(payload["period"])
    if not 4 <= period <= 12:
        raise BoxScoreError("The NBA box has an invalid final period")
    required_time = (48 + 5 * (period - 4)) * 5 * 60
    lines = {}
    scores = []
    for side in ("home", "away"):
        team = payload[f"{side}Team"]
        team_id = str(team["teamId"])
        if team_id != game[f"{side}_team_id"]:
            raise BoxScoreError("The NBA box teams do not match the canonical matchup")
        score = integer(team["score"])
        scores.append(score)
        if game[f"{side}_score"] is not None and game[f"{side}_score"] != score:
            raise BoxScoreError("The NBA box score conflicts with the canonical result")
        active = [official_line(game, payload, p, team_id) for p in team["players"]]
        played = [line for line in active if line["disposition"] == "played"]
        if (len(played) < 5 or abs(sum(p["seconds"] for p in played) - required_time) > len(played)
                or sum(p["stats"]["PTS"] for p in played) != score
                or any(p["seconds"] > required_time / 5 for p in played)):
            raise BoxScoreError("The NBA box is missing playing time or scoring")
        for line in active:
            if line["player_id"] in lines:
                raise BoxScoreError("The NBA box has duplicate player identities")
            lines[line["player_id"]] = line
        for player in team.get("inactives", []):
            line = player_line(player, team_id, inactive=True)
            stored = lines.setdefault(line["player_id"], line)
            if stored["team_id"] != team_id or stored["disposition"] != "did_not_play":
                raise BoxScoreError("The NBA box has conflicting inactive player identities")
    if scores[0] == scores[1]:
        raise BoxScoreError("The NBA final score is tied")
    return [lines[key] for key in sorted(lines)]
