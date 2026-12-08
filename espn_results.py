"""Completed NBA team results from ESPN's public scoreboard.

stats.nba.com and cdn.nba.com refuse requests from cloud hosts, so the saved
current-season snapshot is extended with ESPN final scores instead.

Matching is done game by game, never by whole day. An ESPN final is matched
to a scheduled game by its home/away team pairing, one-to-one, within
``MATCH_WINDOW_DAYS`` of the scheduled Eastern Time date. The ESPN start time
(converted to Eastern Time) is the date the game was really played, so a game
the NBA moved by a day is still recorded under its NBA game ID. That ID is how
saved predictions are found and settled.

What is still refused (and only for the game concerned, never for the day or
the days after it):

* a final whose score is tied or whose winner flag disagrees with the score;
* a final that ESPN lists twice for the same pairing on one scoreboard;
* a final that matches no scheduled game at all. It is quarantined and
  reported as a discrepancy instead of being invented into the results.

A scheduled game that is not final yet stays "unresolved". Unresolved games
only limit ``complete_through`` (the last day whose games are all accounted
for); they never stop other games from being recorded. A game that ESPN's
scoreboard shows no trace of, once it is safely in the past, is "excused" as
not played as scheduled and listed in the outcome.
"""
import logging
from dataclasses import dataclass, field
from datetime import date, timedelta
from zoneinfo import ZoneInfo

import pandas as pd
import requests
from nba_api.stats.static import teams

logger = logging.getLogger(__name__)

SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"
REQUEST_TIMEOUT_SECONDS = 8
MAX_DAYS = 45
MATCH_WINDOW_DAYS = 3
EXCUSE_GRACE_DAYS = 3
GAP_LOOKBACK_DAYS = 14
EXTRA_DAY_LIMIT = 14
REGULAR_SEASON_PREFIX = "00226"
FINAL_STATUS = "STATUS_FINAL"
NOT_PLAYED_STATUSES = {"STATUS_POSTPONED", "STATUS_CANCELED", "STATUS_CANCELLED"}
EASTERN = ZoneInfo("America/New_York")
ESPN_TEAM_ALIASES = {"LA Clippers": "Los Angeles Clippers"}

RESULT_COLUMNS = [
    "SEASON_ID", "TEAM_ID", "TEAM_ABBREVIATION", "TEAM_NAME", "GAME_ID",
    "GAME_DATE", "MATCHUP", "WL", "PTS",
]


class EspnUnavailable(RuntimeError):
    """ESPN could not be reached or returned unusable data."""


@dataclass
class ReconcileOutcome:
    """Everything learned from one reconciliation; all lists are JSON-safe."""

    rows: pd.DataFrame
    complete_through: date
    moved: list = field(default_factory=list)
    unscheduled: list = field(default_factory=list)
    rejected: list = field(default_factory=list)
    unresolved: list = field(default_factory=list)
    excused: list = field(default_factory=list)
    days_requested: list = field(default_factory=list)
    days_failed: list = field(default_factory=list)
    latest_final_date: date | None = None

    def summary(self):
        return {
            "moved": len(self.moved),
            "unscheduled": len(self.unscheduled),
            "rejected": len(self.rejected),
            "unresolved": len(self.unresolved),
            "excused": len(self.excused),
            "days_failed": len(self.days_failed),
        }


def fetch_scoreboard(day):
    try:
        response = requests.get(
            SCOREBOARD_URL,
            params={"dates": f"{day:%Y%m%d}"},
            headers={"User-Agent": "CourtVisionPro/1.0"},
            timeout=REQUEST_TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as error:
        raise EspnUnavailable(type(error).__name__) from error


def _team_lookup():
    return {team["full_name"]: team for team in teams.get_teams()}


def _normalize_game_id(value):
    game_id = str(value).strip()
    return game_id.zfill(10) if game_id.isdigit() else game_id


def _et_date(value, fallback):
    """Eastern Time date of an ISO timestamp; ``fallback`` if unreadable."""
    stamp = pd.to_datetime(value, utc=True, errors="coerce")
    if pd.isna(stamp):
        return fallback
    return stamp.tz_convert(EASTERN).date()


def _parse_events(payload, team_by_name, day):
    """Return (events, problems) for one scoreboard payload.

    A malformed or invalid event is reported and skipped on its own; the
    other events of the day are unaffected.
    """
    if not isinstance(payload, dict) or not isinstance(payload.get("events"), list):
        raise ValueError("ESPN scoreboard has no events list.")
    events, problems = [], []
    for position, raw in enumerate(payload["events"]):
        try:
            competition = raw["competitions"][0]
            status = competition["status"]["type"]["name"]
            sides = {}
            for competitor in competition["competitors"]:
                name = competitor["team"]["displayName"]
                team = team_by_name[ESPN_TEAM_ALIASES.get(name, name)]
                sides[competitor["homeAway"]] = {
                    "team": team,
                    "score": int(competitor["score"]) if status == FINAL_STATUS else 0,
                    "winner": bool(competitor.get("winner")),
                }
            home, away = sides["home"], sides["away"]
        except (KeyError, TypeError, ValueError, IndexError) as error:
            problems.append({
                "day": day.isoformat(),
                "reason": f"unreadable event ({type(error).__name__})",
            })
            continue

        key = (str(home["team"]["id"]), str(away["team"]["id"]))
        event = {
            "id": str(raw.get("id") or f"{day.isoformat()}:{position}:{key}"),
            "provider_id": str(raw.get("id", "")).isdigit(),
            "key": key,
            "status": status,
            "final": status == FINAL_STATUS,
            "date": _et_date(raw.get("date"), day),
            "start_utc": pd.to_datetime(raw.get("date"), utc=True, errors="coerce"),
            "home": home,
            "away": away,
            "label": f"{away['team']['abbreviation']} @ {home['team']['abbreviation']}",
        }
        if event["final"]:
            if home["score"] == away["score"]:
                problems.append({
                    "day": day.isoformat(), "game": event["label"],
                    "reason": "tied final score",
                })
                continue
            if home["winner"] == away["winner"] or (
                home["winner"] != (home["score"] > away["score"])
            ):
                problems.append({
                    "day": day.isoformat(), "game": event["label"],
                    "reason": "winner flag disagrees with the score",
                })
                continue
        events.append(event)

    finals = {}
    for event in events:
        if event["final"]:
            finals.setdefault(event["key"], []).append(event)
    duplicated = {key for key, items in finals.items() if len(items) > 1}
    for key in duplicated:
        problems.append({
            "day": day.isoformat(), "game": finals[key][0]["label"],
            "reason": "duplicate final for the same pairing",
        })
    events = [
        event for event in events
        if not (event["final"] and event["key"] in duplicated)
    ]
    return events, problems


def _result_rows(game_id, day, game, season_id):
    rows = []
    for side, other, venue in (("home", "away", "vs."), ("away", "home", "@")):
        team, opponent = game[side]["team"], game[other]["team"]
        rows.append({
            "SEASON_ID": season_id,
            "TEAM_ID": int(team["id"]),
            "TEAM_ABBREVIATION": team["abbreviation"],
            "TEAM_NAME": team["full_name"],
            "GAME_ID": game_id,
            "GAME_DATE": day.isoformat(),
            "MATCHUP": f"{team['abbreviation']} {venue} {opponent['abbreviation']}",
            "WL": "W" if game[side]["winner"] else "L",
            "PTS": game[side]["score"],
        })
    return rows


def _schedule_games(scheduled, have_game_ids):
    """Scheduled games as dicts with a normalized ID, pairing and ET date."""
    games = []
    for _, row in scheduled.iterrows():
        game_id = _normalize_game_id(row["gameId"])
        try:
            when = date.fromisoformat(str(row["game_date"]))
        except ValueError:
            continue
        games.append({
            "id": game_id,
            "date": when,
            "key": (str(row["homeTeam_teamId"]), str(row["awayTeam_teamId"])),
            "regular": game_id.startswith(REGULAR_SEASON_PREFIX),
            "have": game_id in have_game_ids,
            "mapping": str(row.get("espn_event_id", "")),
            "status": str(row.get("gameStatus", "")),
        })
    return games


def _match(events, games, window):
    """One-to-one match of events to scheduled games by pairing and date.

    The closest date wins, so a rematch inside the window cannot steal
    another game's result. Returns {event id: scheduled game}.
    """
    by_key = {}
    for game in games:
        by_key.setdefault(game["key"], []).append(game)
    options = []
    for event in events:
        for game in by_key.get(event["key"], []):
            gap = abs((event["date"] - game["date"]).days)
            if gap <= window:
                options.append((gap, event["date"], game["date"],
                                event["id"], game["id"], event, game))
    options.sort(key=lambda item: item[:5])
    matched, used = {}, set()
    for _, _, _, event_id, game_id, event, game in options:
        if event_id in matched or game_id in used:
            continue
        matched[event_id] = game
        used.add(game_id)
    # A final that is not on its scheduled date could belong to another
    # still-open game of the same pairing inside the window. Guessing could
    # settle the wrong game, so leave both unresolved instead.
    for event in events:
        game = matched.get(event["id"])
        if game is None or event["date"] == game["date"]:
            continue
        rivals = [
            other for other in by_key.get(event["key"], [])
            if other["id"] != game["id"] and other["id"] not in used
            and not other["have"]
            and abs((event["date"] - other["date"]).days) <= window
        ]
        if rivals:
            del matched[event["id"]]
    return matched


def scan_start(scheduled, have_game_ids, latest, today,
               lookback=GAP_LOOKBACK_DAYS):
    """First day to examine: the day after the snapshot, or earlier.

    A scheduled regular-season game from the last ``lookback`` days that has
    no saved result (for example one that finished after an earlier run) pulls
    the start back to just before it, so such gaps are revisited. Older
    unplayed games are ignored so one postponed game cannot stretch the scan
    window forever.
    """
    start = latest
    floor = latest - timedelta(days=lookback)
    for game in _schedule_games(scheduled, have_game_ids):
        if (
            game["regular"] and not game["have"]
            and floor <= game["date"] <= min(latest, today)
        ):
            start = min(start, game["date"] - timedelta(days=1))
    return start


def reconcile_results(
    scheduled, after_date, through_date, season_id="22026", fetch=None,
    have_game_ids=frozenset(), window=MATCH_WINDOW_DAYS,
    grace=EXCUSE_GRACE_DAYS,
):
    """Match ESPN finals to the saved schedule for days after ``after_date``.

    ``scheduled`` is the saved schedule with ``gameId``, ``game_date`` (ET,
    text) and ``homeTeam_teamId`` / ``awayTeam_teamId`` columns.
    ``have_game_ids`` are games whose results are already saved; ESPN finals
    that match them are ignored. Raises EspnUnavailable only when the first
    request fails and nothing has been confirmed yet.
    """
    fetch = fetch or fetch_scoreboard
    team_by_name = _team_lookup()
    have = {_normalize_game_id(game_id) for game_id in have_game_ids}
    games = _schedule_games(scheduled, have)
    canonical = "nba_source" in scheduled
    mapping = {game["mapping"]: game for game in games if game["mapping"].isdigit()}

    def match_results():
        if not canonical:
            return _match(list(events.values()), games, window)
        return {
            event_id: mapping[event_id] for event_id, event in events.items()
            if event_id in mapping and event["key"] == mapping[event_id]["key"]
            and mapping[event_id]["status"] != "canceled"
        }

    first_day = after_date + timedelta(days=1)
    last_day = min(through_date, after_date + timedelta(days=MAX_DAYS))
    needed = [
        date.fromordinal(day)
        for day in range(first_day.toordinal(), last_day.toordinal() + 1)
    ]

    outcome = ReconcileOutcome(rows=pd.DataFrame(columns=RESULT_COLUMNS),
                               complete_through=after_date)
    events, fetched, failed = {}, set(), set()
    state = {"successes": 0, "consecutive_failures": 0}

    def request(day):
        """Fetch one day; returns False when the scan should stop."""
        if state.get("stopped"):
            return False
        if day in fetched or day in failed:
            return True
        try:
            payload = fetch(day)
            found, problems = _parse_events(payload, team_by_name, day)
        except EspnUnavailable:
            if state["successes"] == 0 and not canonical:
                raise
            failed.add(day)
            state["consecutive_failures"] += 1
            logger.warning("ESPN unavailable for %s.", day)
        except (AttributeError, TypeError, ValueError) as error:
            failed.add(day)
            state["consecutive_failures"] += 1
            logger.warning("Unusable ESPN payload for %s (%s).", day,
                           type(error).__name__)
        else:
            state["successes"] += 1
            state["consecutive_failures"] = 0
            fetched.add(day)
            outcome.days_requested.append(day.isoformat())
            outcome.rejected.extend(problems)
            for event in found:
                events.setdefault(event["id"], event)
            return True
        # Two failures in a row mean an outage: stop rather than keep waiting.
        if state["consecutive_failures"] >= 2:
            state["stopped"] = True
            return False
        return True

    for day in needed:
        if not request(day):
            break

    def unresolved_games(matched_ids):
        return [
            game for game in games
            if game["regular"] and not game["have"]
            and first_day <= game["date"] <= last_day
            and game["id"] not in matched_ids
        ]

    def final_ids(matches):
        return {
            game["id"] for event_id, game in matches.items()
            if events[event_id]["final"]
        }

    matched = match_results()
    # A game that is not final on its scheduled day may have been moved:
    # look at the days around it before calling it unresolved.
    extra = 0
    for game in unresolved_games(final_ids(matched)):
        # A game still to be played today can only have moved earlier.
        lookahead = window if game["date"] < through_date else 0
        for offset in range(-window, lookahead + 1):
            day = game["date"] + timedelta(days=offset)
            if (
                first_day <= day <= last_day and day not in fetched
                and day not in failed and extra < EXTRA_DAY_LIMIT
            ):
                extra += 1
                if not request(day):
                    break
    matched = match_results()
    matched_ids = final_ids(matched)
    final_dates = [event["date"] for event in events.values() if event["final"]]
    outcome.latest_final_date = max(final_dates, default=None)

    rows = []
    if canonical:
        teams_by_id = {str(team["id"]): team for team in team_by_name.values()}
        for row in scheduled.to_dict("records"):
            game_id = _normalize_game_id(row["gameId"])
            if (not row.get("nba_source") or row["gameStatus"] != "final"
                    or game_id in have or not game_id.startswith(REGULAR_SEASON_PREFIX)):
                continue
            try:
                played = date.fromisoformat(row["game_date"])
                home, away = (int(row[name]) for name in ("home_score", "away_score"))
                if not first_day <= played <= last_day or min(home, away) < 0 or home == away:
                    continue
                home_team = teams_by_id[str(row["homeTeam_teamId"])]
                away_team = teams_by_id[str(row["awayTeam_teamId"])]
            except (KeyError, TypeError, ValueError):
                continue
            final = {"home": {"team": home_team, "score": home, "winner": home > away},
                     "away": {"team": away_team, "score": away, "winner": away > home}}
            rows.extend(_result_rows(game_id, played, final, season_id))
            matched_ids.add(game_id)
            outcome.latest_final_date = max(played, outcome.latest_final_date or played)
    official_final_ids = {row["GAME_ID"] for row in rows}
    for event_id, game in matched.items():
        event = events[event_id]
        if (not event["final"] or not game["regular"] or game["have"]
                or game["id"] in official_final_ids):
            continue
        if event["date"] != game["date"]:
            outcome.moved.append({
                "game_id": game["id"], "game": event["label"],
                "scheduled_date": game["date"].isoformat(),
                "played_date": event["date"].isoformat(),
            })
        rows.extend(_result_rows(game["id"], event["date"], event, season_id))

    for event_id, event in events.items():
        if event_id in matched or not event["final"]:
            continue
        if event["date"] <= after_date or event["date"] > through_date:
            continue
        outcome.unscheduled.append({
            "game": event["label"], "date": event["date"].isoformat(),
            "reason": ("no verified NBA-to-ESPN mapping" if canonical else
                       f"no scheduled game with this pairing within {window} days"),
        })
        logger.warning("ESPN final %s on %s matches no scheduled game; "
                       "quarantined.", event["label"], event["date"])

    seen_keys = {}
    for event in events.values():
        seen_keys.setdefault(event["key"], []).append(event)
    unresolved_ids = set()
    for game in unresolved_games(matched_ids):
        around = range(
            max((game["date"] - timedelta(days=window)), first_day).toordinal(),
            (game["date"] + timedelta(days=grace)).toordinal() + 1,
        )
        covered = all(date.fromordinal(o) in fetched for o in around)
        traces = [
            event for event in seen_keys.get(game["key"], [])
            if abs((event["date"] - game["date"]).days) <= window
        ]
        entry = {
            "game_id": game["id"], "date": game["date"].isoformat(),
        }
        if canonical and game["status"] in {"canceled", "postponed"}:
            outcome.excused.append({**entry, "reason": "NBA postponed or canceled"})
        elif not canonical and traces and all(e["status"] in NOT_PLAYED_STATUSES for e in traces):
            outcome.excused.append({**entry, "reason": "postponed or canceled"})
        elif (
            not canonical and not traces and covered
            and game["date"] <= through_date - timedelta(days=grace)
        ):
            outcome.excused.append(
                {**entry, "reason": "not on ESPN's scoreboard; not played "
                                    "as scheduled"})
        else:
            unresolved_ids.add(game["id"])
            outcome.unresolved.append({
                **entry,
                "reason": "not final yet" if traces else "no ESPN result",
            })

    complete = after_date
    day = first_day
    unresolved_days = {
        game["date"] for game in games if game["id"] in unresolved_ids
    }
    unresolved_days.update(date.fromisoformat(item["date"]) for item in outcome.unscheduled)
    unresolved_days.update(date.fromisoformat(item["day"]) for item in outcome.rejected)
    unresolved_days.update(
        event["date"] for event_id, event in events.items()
        if event_id not in matched and not event["final"]
        and event["status"] not in NOT_PLAYED_STATUSES
    )
    while day <= last_day:
        if day in unresolved_days or day not in fetched:
            break
        complete = day
        day += timedelta(days=1)
    outcome.complete_through = complete
    outcome.days_failed = sorted(d.isoformat() for d in failed)

    frame = pd.DataFrame(rows, columns=RESULT_COLUMNS)
    if frame.duplicated(["GAME_ID", "TEAM_ID"]).any():
        raise ValueError("ESPN results contain duplicate team-game rows.")
    outcome.rows = frame
    return outcome


def fetch_missing_team_results(
    scheduled, after_date, through_date, season_id="22026", fetch=None,
    have_game_ids=frozenset(),
):
    """Return (rows, complete_through) for the days after ``after_date``."""
    outcome = reconcile_results(
        scheduled, after_date, through_date, season_id=season_id,
        fetch=fetch, have_game_ids=have_game_ids,
    )
    return outcome.rows, outcome.complete_through
