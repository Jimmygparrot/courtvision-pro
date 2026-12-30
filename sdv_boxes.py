"""Adapt SportsDataVerse player logs to the verified rotation publisher."""
from tempfile import TemporaryDirectory
from pathlib import Path

from canonical_schedule import NBA_TEAMS
from player_box_scores import BoxScoreError, STAT_KEYS
from player_cache_updater.models import SourceError
from player_cache_updater.normalize import normalize_source_frame, normalize_game_ids
from player_cache_updater.schema import SOURCE_URL, SEASON
from player_cache_updater.source import download_source, read_source_file


def load(season, today):
    if season != SEASON:
        raise SourceError("Unconfigured SportsDataVerse season")
    with TemporaryDirectory() as folder:
        path = Path(folder) / "logs.csv"
        download_source(SOURCE_URL, path, timeout=25)
        raw = read_source_file(path)
    source = normalize_source_frame(raw, int(season[:4]), today)
    # A rejected or conflicting row invalidates its whole game, even for a bench player.
    ids, _ = normalize_game_ids(raw["game_id"])
    counts = ids.value_counts()
    return {key: group.to_dict("records") for key, group in source.rows.groupby("Game_ID")
            if len(group) == counts[key]}


def rotation(game, logs):
    rows = logs.get(game["game_id"], [])
    if not rows or game["disputed"] or None in (game["home_score"], game["away_score"]):
        raise BoxScoreError("Missing or disputed SportsDataVerse game")
    home, away = (NBA_TEAMS[game[s + "_team_id"]]["abbreviation"] for s in ("home", "away"))
    sides = {f"{home} vs. {away}": "home", f"{away} @ {home}": "away"}
    lines = {}
    for row in rows:
        side = sides[row["MATCHUP"]]
        pid = row["Player_ID"]
        won = game[side + "_score"] == max(game["home_score"], game["away_score"])
        if (pid in lines or row["Game_ID"] != game["game_id"]
                or row["_date"].date() != game["game_date"]
                or row["WL"] != ("W" if won else "L") or row["MIN"] <= 0
                or row["PTS"] != 2 * row["FGM"] + row["FG3M"] + row["FTM"]):
            raise BoxScoreError("Inconsistent SportsDataVerse appearance")
        lines[pid] = dict(player_id=pid, team_id=game[side + "_team_id"], disposition="played",
                          reason="", seconds=60 * row["MIN"], stats={k: row[k] for k in STAT_KEYS})
    periods = set(range(9))
    for side, other in (("home", "away"), ("away", "home")):
        team = [p for p in lines.values() if p["team_id"] == game[side + "_team_id"]]
        margin = game[side + "_score"] - game[other + "_score"]
        if (not margin or len(team) < 5
                or sum(p["stats"]["PTS"] for p in team) != game[side + "_score"]
                or sum(p["stats"]["PLUS_MINUS"] for p in team) != 5 * margin):
            raise BoxScoreError("Incomplete SportsDataVerse rotation")
        # Each reported whole minute may differ from actual time by half a minute.
        minutes = sum(p["seconds"] for p in team) / 60
        periods = {ot for ot in periods if abs(minutes - 5 * (48 + 5 * ot)) <= len(team) / 2
                   and max(p["seconds"] for p in team) <= 60 * (48 + 5 * ot)}
    if len(periods) != 1:
        raise BoxScoreError("Inconsistent SportsDataVerse minutes")
    return [lines[k] for k in sorted(lines)], "SportsDataVerse player game logs", None
