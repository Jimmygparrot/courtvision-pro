"""Publish a validated NBA schedule and replay the legacy tipoff repair."""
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


def refresh_canonical_schedule(path, today, apply, season, fetch=None, nba_fetch=None,
                               page_fetch=None, results_after=None):
    """Publish one atomic snapshot containing official games and verified mappings."""
    import canonical_schedule as canonical
    import requests

    path = Path(path)
    fetch = fetch or espn_results.fetch_scoreboard
    if nba_fetch is None:
        nba_fetch = canonical.fetch_json
        page_fetch = page_fetch or canonical.fetch_games_page
    result = {
        "component": "schedule", "status": "error", "updated": False,
        "changes": [], "unscheduled": [], "message": None,
        "inserted": [], "resolved": [], "mapped": [], "provider_warnings": [],
    }
    try:
        if path.exists():
            original = path.read_bytes().decode("utf-8")
            raw = pd.read_csv(io.StringIO(original), dtype=str, keep_default_na=False)
            if not set(canonical.REQUIRED) <= set(raw):
                raise ValueError("Saved schedule columns are incomplete")
        else:
            original = ""
            raw = pd.DataFrame(columns=canonical.REQUIRED)
        before = canonical.merge_official(raw.to_dict("records"), {})
        # Cover the same bounded historical batch as team reconciliation, as
        # well as the ordinary recent slate. A stale team snapshot must not
        # depend on the failing date still being within three days of today.
        first = today - timedelta(days=LOOKBACK_DAYS)
        recovery_days = set()
        if results_after is not None:
            recovery_end = min(today, results_after + timedelta(days=espn_results.MAX_DAYS))
            recovery_days = {
                results_after + timedelta(days=offset)
                for offset in range(1, (recovery_end - results_after).days + 1)
            }

        lookahead = LOOKAHEAD_DAYS
        season_available = True
        try:
            observations = canonical.official_rows(nba_fetch(canonical.NBA_SCHEDULE_URL), season)
        except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError) as error:
            if page_fetch is None and not any(r.get("nba_source") for r in before.values()):
                raise
            result["provider_warnings"].append(f"NBA season feed unavailable ({_safe(error)})")
            season_available = False
            lookahead = 3
            days = recovery_days | {
                today + timedelta(days=offset) for offset in range(-LOOKBACK_DAYS, lookahead + 1)
            }
            observations, warnings = (canonical.fallback_schedule(sorted(days), season, page_fetch)
                                      if page_fetch else ({}, []))
            result["provider_warnings"].extend(warnings)
            if len(warnings) == len(days) and not any(r.get("nba_source") for r in before.values()):
                raise ValueError("No usable official NBA schedule response") from error
        try:
            observations = canonical.apply_live_snapshot(
                nba_fetch(canonical.NBA_LIVE_URL)["scoreboard"], today, season, observations
            )
        except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError) as error:
            result["provider_warnings"].append(f"NBA live board unavailable ({_safe(error)})")
        records = canonical.merge_official(before.values(), observations)
        events = {}
        lookup = espn_results._team_lookup()
        days = sorted(recovery_days | {
            first + timedelta(days=offset) for offset in range(LOOKBACK_DAYS + lookahead + 1)
        })
        consecutive_failures = 0
        previous_day = None
        for day in days:
            if previous_day is None or day - previous_day > timedelta(days=1) or day == first:
                consecutive_failures = 0
            previous_day = day
            if consecutive_failures >= 2:
                continue
            try:
                found, rejected = espn_results._parse_events(fetch(day), lookup, day)
            except (espn_results.EspnUnavailable, AttributeError, TypeError, ValueError) as error:
                result["provider_warnings"].append(f"ESPN {day} unavailable ({_safe(error)})")
                consecutive_failures += 1
            else:
                consecutive_failures = 0
                if rejected:
                    result["provider_warnings"].append(f"ESPN {day} rejected {len(rejected)} event(s)")
                for event in found:
                    if event["id"] in events:
                        raise ValueError(f"Duplicate ESPN event {event['id']}")
                    events[event["id"]] = event
        if season_available and page_fetch is not None:
            # A successful season response can still predate schedule changes.
            # Use a copy for discovery so a provisional link cannot hide an
            # ambiguity when the official daily cards are merged.
            probe = {key: row.copy() for key, row in records.items()}
            gaps = canonical.link_espn(probe, events)
            dates = sorted({
                events[item["event_id"]]["date"] for item in gaps
                if events[item["event_id"]]["date"] in days
                and item["reason"] == "no verified official game"
            })
            if dates:
                daily, warnings = canonical.fallback_schedule(dates, season, page_fetch)
                result["provider_warnings"].extend(warnings)
                records = canonical.merge_official(records.values(), daily)

        if not season_available and not observations and not events:
            raise ValueError("No usable official NBA schedule response")
        result["unscheduled"] = canonical.link_espn(records, events)
        result["mapped"] = sorted(
            game_id for game_id, row in records.items()
            if row.get(canonical.MAPPING_COLUMN)
            and not before.get(game_id, {}).get(canonical.MAPPING_COLUMN)
        )
        result["inserted"] = sorted(records.keys() - before.keys())
        for game_id in sorted(records.keys() & before.keys()):
            previous, current = before[game_id], records[game_id]
            if (not all(team in canonical.NBA_TEAMS for team in canonical.pairing(previous))
                    and all(team in canonical.NBA_TEAMS for team in canonical.pairing(current))
                    and current[TIME_COLUMN] and current["gameStatus"] != "unknown"):
                result["resolved"].append(game_id)
            if previous[TIME_COLUMN] != current[TIME_COLUMN]:
                result["changes"].append({"game_id": game_id,
                                          "from_utc": previous[TIME_COLUMN],
                                          "to_utc": current[TIME_COLUMN]})
        columns = list(dict.fromkeys([*raw.columns, *canonical.EXTRA]))
        frame = pd.DataFrame(records.values(), columns=columns).fillna("")
        proposed = frame.to_csv(index=False, lineterminator="\r\n" if "\r\n" in original else "\n")
        if proposed == original:
            result["_snapshot"] = frame
            result["status"] = "up_to_date"
            return result
        if apply:
            _atomic_write(path, proposed)
            result["updated"] = True
        result["status"] = "updated"
        result["_snapshot"] = frame
    except (OSError, requests.RequestException, AttributeError, KeyError, TypeError, ValueError) as error:
        result["message"] = f"Canonical NBA schedule could not be refreshed ({_safe(error)})"
    return result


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
