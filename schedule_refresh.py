"""Keep the saved NBA schedule in step with rescheduled games.

The saved schedule (``data/nba_schedule_<season>.csv``) was captured once, so
a game the NBA later moved (like IND @ ATL and TOR @ SAS on 2026-12-02) kept
its old date. This module compares the schedule with ESPN's scoreboard for a
window around today and corrects only the tipoff time of games that moved.

Safety rules:

* Games are matched to ESPN events by home/away pairing within a few days,
  one-to-one, using ``espn_results``.
* Rows are never added or removed, and only ``gameDateTimeUTC`` changes. Every
  other value is carried over exactly.
* A run proposing more than ``MAX_CHANGES`` corrections is refused as
  suspicious; nothing is written.
* A write is atomic, validated by reading it back, and skipped entirely when
  nothing changed, so repeated runs create no commits.
"""
import io
import logging
import os
import tempfile
from datetime import timedelta
from pathlib import Path

import pandas as pd

import espn_results

logger = logging.getLogger(__name__)

LOOKBACK_DAYS = 3
LOOKAHEAD_DAYS = 14
TOLERANCE = timedelta(minutes=15)
MAX_CHANGES = 30
TIME_COLUMN = "gameDateTimeUTC"
TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def _safe(error):
    return f"{type(error).__name__}: {str(error)[:200]}"


def _atomic_write(path, text):
    path = Path(path)
    descriptor, temporary = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(text.encode("utf-8"))
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def refresh_schedule(path, today, apply, fetch=None, read_schedule=None):
    """Correct moved tipoffs in the saved schedule; returns a status dict."""
    result = {
        "component": "schedule", "status": "error", "updated": False,
        "changes": [], "unscheduled": [], "message": None,
    }
    path = Path(path)
    fetch = fetch or espn_results.fetch_scoreboard
    try:
        original = path.read_text(encoding="utf-8")
        raw = pd.read_csv(io.StringIO(original), dtype=str,
                          keep_default_na=False)
        if TIME_COLUMN not in raw.columns:
            raise ValueError(f"The schedule has no {TIME_COLUMN} column.")
        if read_schedule is None:
            import nba_predictions
            read_schedule = nba_predictions._read_saved_schedule
        scheduled = read_schedule(path)
    except Exception as error:
        result["message"] = f"Saved schedule is unreadable ({_safe(error)})."
        return result

    first = today - timedelta(days=LOOKBACK_DAYS)
    last = today + timedelta(days=LOOKAHEAD_DAYS)
    team_by_name = espn_results._team_lookup()
    events, fetched, failures = {}, 0, 0
    day = first
    while day <= last:
        try:
            found, _ = espn_results._parse_events(fetch(day), team_by_name, day)
        except espn_results.EspnUnavailable:
            failures += 1
            if fetched == 0 or failures >= 2:
                result["message"] = (
                    "ESPN scoreboard unavailable; the schedule was not "
                    "checked."
                )
                return result
        except (AttributeError, TypeError, ValueError) as error:
            result["message"] = f"Unusable ESPN scoreboard ({_safe(error)})."
            return result
        else:
            fetched += 1
            failures = 0
            for event in found:
                events.setdefault(event["id"], event)
        day += timedelta(days=1)

    window = espn_results.MATCH_WINDOW_DAYS
    games = [
        game for game in espn_results._schedule_games(scheduled, frozenset())
        if first - timedelta(days=window) <= game["date"]
        <= last + timedelta(days=window)
    ]
    matched = espn_results._match(list(events.values()), games, window)

    by_id = {
        espn_results._normalize_game_id(game_id): index
        for index, game_id in raw["gameId"].items()
    }
    changes = []
    for event_id, game in matched.items():
        event = events[event_id]
        start = event["start_utc"]
        if pd.isna(start) or not game["regular"] or game["id"] not in by_id:
            continue
        index = by_id[game["id"]]
        saved = pd.to_datetime(raw.at[index, TIME_COLUMN], utc=True,
                               errors="coerce")
        if pd.isna(saved) or abs(start - saved) >= TOLERANCE:
            changes.append({
                "game_id": game["id"], "game": event["label"],
                "from_utc": None if pd.isna(saved) else saved.strftime(TIME_FORMAT),
                "to_utc": start.strftime(TIME_FORMAT),
                "from_date": game["date"].isoformat(),
                "to_date": event["date"].isoformat(),
                "_index": index,
            })

    matched_events = set(matched)
    changes.sort(key=lambda change: change["game_id"])
    result["unscheduled"] = [
        {"game": event["label"], "date": event["date"].isoformat()}
        for event_id, event in events.items()
        if event_id not in matched_events
        and first <= event["date"] <= last
        and event["status"] != "STATUS_CANCELED"
    ]

    result["changes"] = [
        {key: value for key, value in change.items() if key != "_index"}
        for change in changes
    ]
    if not changes:
        result["status"] = "up_to_date"
        return result
    if len(changes) > MAX_CHANGES:
        result["message"] = (
            f"{len(changes)} schedule corrections were proposed (limit "
            f"{MAX_CHANGES}); nothing was changed."
        )
        result["changes"] = []
        return result

    updated = raw.copy()
    for change in changes:
        updated.at[change["_index"], TIME_COLUMN] = change["to_utc"]
    eol = "\r\n" if "\r\n" in original else "\n"
    proposed = updated.to_csv(index=False, lineterminator=eol)

    try:
        check = pd.read_csv(io.StringIO(proposed), dtype=str,
                            keep_default_na=False)
        others = [column for column in raw.columns if column != TIME_COLUMN]
        if len(check) != len(raw) or list(check.columns) != list(raw.columns):
            raise ValueError("Rows or columns would change.")
        if not check[others].equals(raw[others]):
            raise ValueError("Other schedule values would change.")
        changed_rows = {change["_index"] for change in changes}
        untouched = [i for i in raw.index if i not in changed_rows]
        if not check.loc[untouched, TIME_COLUMN].equals(
            raw.loc[untouched, TIME_COLUMN]
        ):
            raise ValueError("Unchanged tipoffs would change.")
    except Exception as error:
        result["message"] = (
            f"Corrected schedule failed validation and was not saved "
            f"({_safe(error)})."
        )
        return result

    result["status"] = "updated"
    if not apply:
        return result
    try:
        _atomic_write(path, proposed)
        read_schedule(path)
    except Exception as error:
        _atomic_write(path, original)
        result.update(
            status="error", changes=[],
            message=f"Write check failed; the schedule was restored "
                    f"({_safe(error)}).",
        )
        return result
    result["updated"] = True
    return result
