import logging
import os
import re
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from weakref import WeakValueDictionary

import pandas as pd
from nba_api.stats.endpoints import (
    boxscoretraditionalv3, commonplayerinfo, playergamelog, teamgamelog,
)


CURRENT_SEASON = "2026-27"
REFRESH_MINUTES = 15
RETRY_MINUTES = 5
MAX_APPEARANCE_CHECKS = 20

_refresh_locks = WeakValueDictionary()
_lock_registry = threading.Lock()


def _player_lock(key):
    with _lock_registry:
        return _refresh_locks.setdefault(key, threading.Lock())
_failed_refresh_until = {}
_empty_refresh_until = {}
_validated_at = {}
_last_successful_at = {}
logger = logging.getLogger(__name__)


class PlayerVerificationError(ValueError):
    """A player's current game log could not be verified safely."""


def prepare_player_directory(players):
    """Keep only unambiguous player IDs with usable display names."""
    players = players.copy()
    missing = {"id", "full_name"} - set(players.columns)
    if missing:
        raise ValueError(f"Player directory is missing columns: {', '.join(sorted(missing))}")
    if "team_name" not in players:
        logger.warning("Player directory has no team metadata.")
        players["team_name"] = None
    players["team_name"] = players["team_name"].map(
        lambda value: value.strip()
        if isinstance(value, str) and value.strip()
        and value.strip().casefold() not in {"nan", "none", "null", "nat", "<na>"}
        else None
    )
    names = players["full_name"]
    valid_names = names.map(
        lambda value: isinstance(value, str)
        and bool(value.strip())
        and not any(
            part.casefold() in {"nan", "none", "null", "nat", "<na>"}
            for part in value.split()
        )
    )
    ids = pd.to_numeric(players["id"], errors="coerce")
    valid_ids = ids.notna() & (ids > 0) & (ids % 1 == 0) & (ids <= 2**53)
    players = players.loc[valid_names & valid_ids].copy()
    players["id"] = ids.loc[players.index].astype("int64")
    players["full_name"] = players["full_name"].str.strip()
    duplicate_ids = players["id"].duplicated(keep=False)
    if (~(valid_names & valid_ids)).any() or duplicate_ids.any():
        logger.warning("Ignoring invalid or ambiguous player directory entries.")
    return players.loc[~duplicate_ids].copy()


def validate_player_games(games, player_id):
    if games.empty:
        return
    columns = [name for name in ("Player_ID", "PLAYER_ID") if name in games]
    if not columns:
        raise RuntimeError("Player statistics are missing player IDs.")
    for column in columns:
        ids = pd.to_numeric(games[column], errors="coerce")
        if ids.isna().any() or not ids.eq(int(player_id)).all():
            raise RuntimeError("Player statistics contain mismatched player IDs.")


def cache_path(player_id, season):
    return (
        Path(__file__).resolve().parent
        / "data"
        / "nba_cache"
        / season
        / f"{player_id}.csv"
    )


def read_cached_games(player_id, season):
    path = cache_path(player_id, season)

    if path.exists():
        try:
            # Keep game IDs as text so leading zeros are not lost.
            games = pd.read_csv(path, dtype={"Game_ID": str, "GAME_ID": str})
        except pd.errors.EmptyDataError:
            return None

        validate_player_games(games, player_id)
        for column in ("Game_ID", "GAME_ID"):
            if column in games.columns:
                numeric = games[column].str.fullmatch(r"\d+").fillna(False)
                games.loc[numeric, column] = (
                    games.loc[numeric, column].str.zfill(10)
                )
        return games

    return None


def _validation_is_fresh(cache_key, now):
    validated_at = _validated_at.get(cache_key)
    return (
        validated_at is not None
        and now - validated_at < timedelta(minutes=REFRESH_MINUTES)
    )


def _game_id_column(games):
    for column in ("Game_ID", "GAME_ID"):
        if column in games.columns:
            return column
    return None


def _latest_game_marker(games):
    if games is None or games.empty or "GAME_DATE" not in games.columns:
        return None

    dates = pd.to_datetime(
        games["GAME_DATE"],
        format="mixed",
        errors="coerce",
    )
    valid_dates = dates.notna()
    if not valid_dates.any():
        return None

    latest_date = dates[valid_dates].max().date()
    latest_rows = games.loc[valid_dates & dates.dt.date.eq(latest_date)]
    game_id_column = _game_id_column(games)
    latest_game_ids = (
        tuple(sorted(latest_rows[game_id_column].dropna().astype(str).unique()))
        if game_id_column else ()
    )
    return latest_date, latest_game_ids


def _merge_game_logs(cached_games, refreshed_games):
    cached = cached_games.copy()
    refreshed = refreshed_games.copy()
    cached_id_column = _game_id_column(cached)
    refreshed_id_column = _game_id_column(refreshed)

    if cached_id_column and refreshed_id_column:
        if cached_id_column != refreshed_id_column:
            refreshed = refreshed.rename(
                columns={refreshed_id_column: cached_id_column}
            )
        game_id_column = cached_id_column
    else:
        game_id_column = cached_id_column or refreshed_id_column

    combined = pd.concat(
        [cached, refreshed],
        ignore_index=True,
        sort=False,
    )

    if game_id_column:
        has_game_id = combined[game_id_column].notna()
        identified = combined.loc[has_game_id].drop_duplicates(
            subset=[game_id_column],
            keep="last",
        )
        unidentified = combined.loc[~has_game_id]
        combined = pd.concat(
            [identified, unidentified],
            ignore_index=True,
            sort=False,
        )
    elif {"GAME_DATE", "MATCHUP"}.issubset(combined.columns):
        has_game_key = combined[["GAME_DATE", "MATCHUP"]].notna().all(axis=1)
        identified = combined.loc[has_game_key].drop_duplicates(
            subset=["GAME_DATE", "MATCHUP"],
            keep="last",
        )
        unidentified = combined.loc[~has_game_key]
        combined = pd.concat(
            [identified, unidentified],
            ignore_index=True,
            sort=False,
        )

    if "GAME_DATE" in combined.columns:
        sort_order = pd.to_datetime(
            combined["GAME_DATE"],
            format="mixed",
            errors="coerce",
        ).sort_values(
            ascending=False,
            na_position="last",
            kind="stable",
        ).index
        combined = combined.iloc[sort_order]

    return combined.reset_index(drop=True)


def _cache_with_warning(games, message, cache_key):
    if games is not None:
        games.attrs["refresh_error"] = message
        last_success = _last_successful_at.get(cache_key)
        games.attrs["verified_at"] = (
            last_success.isoformat() if last_success else None
        )
    return games


def _verified_games(games, cache_key, when):
    _validated_at[cache_key] = when
    _last_successful_at[cache_key] = when
    games.attrs["refresh_error"] = None
    games.attrs["verified_at"] = when.isoformat()
    return games


def player_stats_verified(games, now=None):
    from verified_player_stats import MAX_SAMPLE_AGE, enabled

    if games is None or games.attrs.get("refresh_error"):
        return False
    if enabled() and games.attrs.get("verification_backend") != "postgres":
        return False
    if games.attrs.get("verification_backend") == "postgres":

        checked = pd.to_datetime(games.attrs.get("coverage_checked_at"), utc=True, errors="coerce")
        current = pd.Timestamp(now or datetime.now(timezone.utc))
        return (games.attrs.get("coverage_verified") is True and pd.notna(checked)
                and timedelta(0) <= current - checked < MAX_SAMPLE_AGE)
    verified = pd.to_datetime(games.attrs.get("verified_at"), utc=True, errors="coerce")
    now = pd.Timestamp(now or datetime.now(timezone.utc))
    return pd.notna(verified) and timedelta(0) <= now - verified < timedelta(
        minutes=REFRESH_MINUTES
    )


def _contains_same_game_data(cached, refreshed):
    cached_id = _game_id_column(cached)
    refreshed_id = _game_id_column(refreshed)
    if not cached_id or not refreshed_id:
        return False

    # Compare values as well as IDs. Replays without changes do not rewrite
    # the cache, while provider corrections to the same ID are merged.
    fields = sorted(set(refreshed) - {refreshed_id, "Player_ID", "PLAYER_ID"})
    if not set(fields) <= set(cached):
        return False

    def normalized(frame, key):
        frame = frame[[key, *fields]].copy()
        frame[key] = frame[key].astype("string").str.strip()
        digits = frame[key].str.fullmatch(r"\d+").fillna(False)
        frame.loc[digits, key] = frame.loc[digits, key].str.zfill(10)
        if frame[key].isna().any() or frame[key].duplicated().any():
            return None
        if "GAME_DATE" in frame:
            frame["GAME_DATE"] = pd.to_datetime(frame["GAME_DATE"], format="mixed", errors="coerce")
        return frame.set_index(key).astype(object).rename_axis(None)

    old = normalized(cached, cached_id)
    new = normalized(refreshed, refreshed_id)
    if old is None or new is None or not new.index.isin(old.index).all():
        return False
    old = old.loc[new.index]
    return bool((old.eq(new) | (old.isna() & new.isna())).fillna(False).to_numpy().all())


def _verify_recent_appearances(player_id, games, season):
    """Cross-check omitted current-team games against NBA player box scores."""
    player_info = commonplayerinfo.CommonPlayerInfo(
        player_id=player_id, timeout=10
    ).get_data_frames()[0]
    if len(player_info) != 1 or int(player_info.iloc[0]["PERSON_ID"]) != int(player_id):
        raise PlayerVerificationError("NBA player identity could not be verified.")
    team_id = int(player_info.iloc[0]["TEAM_ID"])
    if team_id <= 0:
        raise PlayerVerificationError("The player's current team could not be verified.")
    team_games = teamgamelog.TeamGameLog(
        team_id=team_id, season=season, timeout=10
    ).get_data_frames()[0]
    if team_games.empty:
        raise PlayerVerificationError("NBA team game log is empty; appearances could not be verified.")
    team_dates = pd.to_datetime(team_games["GAME_DATE"], format="mixed", errors="coerce")
    if (
        team_dates.isna().any()
        or not team_games["Game_ID"].astype(str).str.fullmatch(r"\d{1,10}").all()
    ):
        raise PlayerVerificationError("NBA team game log is incomplete.")
    ids = set()
    if not games.empty:
        game_id_column = _game_id_column(games)
        if (
            not game_id_column
            or not games[game_id_column].astype(str).str.fullmatch(r"\d{1,10}").all()
        ):
            raise PlayerVerificationError("NBA player game log is missing game IDs.")
        ids = {str(value).strip().zfill(10) for value in games[game_id_column]}
        dates = pd.to_datetime(games["GAME_DATE"], format="mixed", errors="coerce")
        if dates.isna().any():
            raise PlayerVerificationError("NBA player game log has invalid dates.")
        if len(games) >= 20:
            team_games = team_games.loc[team_dates >= dates.nlargest(20).min()]

    missing = [
        (str(row["Game_ID"]).strip().zfill(10), row["GAME_DATE"])
        for _, row in team_games.iterrows()
        if str(row["Game_ID"]).strip().zfill(10) not in ids
    ]
    if len(missing) > MAX_APPEARANCE_CHECKS:
        raise PlayerVerificationError("Too many team games to verify player appearances safely.")
    for game_id, game_date in missing:
        box = boxscoretraditionalv3.BoxScoreTraditionalV3(
            game_id=game_id, timeout=10
        ).get_data_frames()[0]
        if box.empty or not {"gameId", "teamId", "personId", "minutes"}.issubset(box):
            raise PlayerVerificationError(f"NBA box score for {game_id} is incomplete.")
        if not box["gameId"].astype(str).str.zfill(10).eq(game_id).all():
            raise PlayerVerificationError(f"NBA box score for {game_id} has a different game ID.")
        team = box[pd.to_numeric(box["teamId"], errors="coerce").eq(team_id)]
        if team.empty:
            raise PlayerVerificationError(f"NBA box score for {game_id} is missing the player's team.")
        person_ids = pd.to_numeric(team["personId"], errors="coerce")
        if person_ids.isna().any() or (person_ids <= 0).any() or (person_ids % 1 != 0).any():
            raise PlayerVerificationError(f"NBA box score for {game_id} has invalid player IDs.")
        appearances = team[person_ids.eq(int(player_id))]
        if len(appearances) > 1:
            raise PlayerVerificationError(f"NBA box score for {game_id} has duplicate player rows.")
        if appearances.empty and person_ids.nunique() < 5:
            raise PlayerVerificationError(f"NBA box score for {game_id} is incomplete.")
        if not appearances.empty:
            minutes = str(appearances.iloc[0]["minutes"] or "").strip()
            if minutes and minutes.lower() != "nan":
                if not re.fullmatch(r"\d+(?::\d+(?:\.\d+)?)?", minutes):
                    raise PlayerVerificationError(
                        f"NBA box score for {game_id} has invalid minutes."
                    )
                parts = minutes.split(":")
                played = any(float(part) > 0 for part in parts)
                if played:
                    raise PlayerVerificationError(
                        f"NBA player log is missing a confirmed appearance on {game_date}."
                    )


def get_player_games(player_id, season="2025-26", force_refresh=False):
    from verified_player_stats import enabled, read_player

    if season == CURRENT_SEASON and enabled():
        return read_player(int(player_id), season)

    path = cache_path(player_id, season)
    cached_games = read_cached_games(player_id, season)

    if season != CURRENT_SEASON and cached_games is not None:
        return cached_games

    cache_key = (str(player_id), season)
    observed_validation = _validated_at.get(cache_key)
    now = datetime.now(timezone.utc)
    if (
        not force_refresh
        and cached_games is not None
        and _validation_is_fresh(cache_key, now)
    ):
        return _verified_games(cached_games, cache_key, _validated_at[cache_key])

    if not force_refresh and _empty_refresh_until.get(cache_key, now) > now:
        if cached_games is None and cache_key in _validated_at:
            return _verified_games(pd.DataFrame(), cache_key, _validated_at[cache_key])
        return _cache_with_warning(
            cached_games if cached_games is not None else pd.DataFrame(),
            "The NBA statistics source returned no current-season games; "
            "showing the last saved game log.", cache_key,
        )
    if not force_refresh and _failed_refresh_until.get(cache_key, now) > now:
        if cached_games is not None:
            return _cache_with_warning(
                cached_games,
                "The NBA statistics refresh recently failed; showing the "
                "last successfully saved game log.", cache_key,
            )
        raise RuntimeError(
            "NBA statistics could not be downloaded. Please retry."
        )

    # A newly stored timestamp marks a refresh completed by another caller.
    # Compare object identity because two validations can share a clock tick.
    with _player_lock(cache_key):
        cached_games = read_cached_games(player_id, season)
        if (
            (not force_refresh or _validated_at.get(cache_key) is not observed_validation)
            and cached_games is not None
            and _validation_is_fresh(
                cache_key,
                datetime.now(timezone.utc),
            )
        ):
            return _verified_games(cached_games, cache_key, _validated_at[cache_key])
        now = datetime.now(timezone.utc)
        if not force_refresh and _empty_refresh_until.get(cache_key, now) > now:
            if cached_games is None and cache_key in _validated_at:
                return _verified_games(pd.DataFrame(), cache_key, _validated_at[cache_key])
            return _cache_with_warning(
                cached_games if cached_games is not None else pd.DataFrame(),
                "The NBA statistics source returned no current-season games; "
                "showing the last saved game log.", cache_key,
            )
        if not force_refresh and _failed_refresh_until.get(cache_key, now) > now:
            if cached_games is not None:
                return _cache_with_warning(
                    cached_games,
                    "The NBA statistics refresh recently failed; showing the "
                    "last successfully saved game log.", cache_key,
                )
            raise RuntimeError(
                "NBA statistics could not be downloaded. Please retry."
            )

        try:
            game_log = playergamelog.PlayerGameLog(
                player_id=player_id,
                season=season,
                timeout=10,
            )
            games = game_log.get_data_frames()[0]

            validate_player_games(games, player_id)
            if season == CURRENT_SEASON:
                _verify_recent_appearances(player_id, games, season)

            if games.empty:
                _validated_at.pop(cache_key, None)
                _empty_refresh_until[cache_key] = (
                    datetime.now(timezone.utc)
                    + timedelta(minutes=REFRESH_MINUTES)
                )
                if cached_games is not None and not cached_games.empty:
                    return _cache_with_warning(
                        cached_games,
                        "The NBA statistics source returned no current-season "
                        "games; showing the last saved game log.", cache_key,
                    )
                return _verified_games(games, cache_key, datetime.now(timezone.utc))

            for column in ("Game_ID", "GAME_ID"):
                if column in games:
                    games[column] = games[column].map(
                        lambda value: str(value).strip().zfill(10)
                        if pd.notna(value) and str(value).strip().isdigit()
                        else value
                    )
            refreshed_marker = _latest_game_marker(games)
            if refreshed_marker is None:
                raise ValueError(
                    "NBA statistics response did not contain valid game dates."
                )

            cached_marker = _latest_game_marker(cached_games)
            if (
                cached_games is not None and cached_marker == refreshed_marker
                and _contains_same_game_data(cached_games, games)
            ):
                _failed_refresh_until.pop(cache_key, None)
                _empty_refresh_until.pop(cache_key, None)
                return _verified_games(cached_games, cache_key, datetime.now(timezone.utc))

            if (
                cached_games is not None
                and cached_marker is not None
                and refreshed_marker[0] < cached_marker[0]
            ):
                _validated_at.pop(cache_key, None)
                _failed_refresh_until[cache_key] = (
                    datetime.now(timezone.utc)
                    + timedelta(minutes=RETRY_MINUTES)
                )
                return _cache_with_warning(
                    cached_games,
                    "The NBA statistics source returned older games than the "
                    "saved log; keeping the last saved statistics.", cache_key,
                )

            merged_games = (
                _merge_game_logs(cached_games, games)
                if cached_games is not None and not cached_games.empty
                else games.copy()
            )
            path.parent.mkdir(parents=True, exist_ok=True)
            temporary_path = path.with_name(f".{path.name}.tmp")
            try:
                merged_games.to_csv(temporary_path, index=False)
                os.replace(temporary_path, path)
            finally:
                if temporary_path.exists():
                    temporary_path.unlink()

            _failed_refresh_until.pop(cache_key, None)
            _empty_refresh_until.pop(cache_key, None)
            return _verified_games(merged_games, cache_key, datetime.now(timezone.utc))

        except Exception as error:
            _empty_refresh_until.pop(cache_key, None)
            _failed_refresh_until[cache_key] = (
                datetime.now(timezone.utc) + timedelta(minutes=RETRY_MINUTES)
            )
            detail = (
                str(error) if isinstance(error, PlayerVerificationError)
                else type(error).__name__
            )
            logger.warning(
                "NBA API refresh failed for player %s, season %s: %s",
                player_id, season, detail,
            )
            if cached_games is not None:
                _validated_at.pop(cache_key, None)
                return _cache_with_warning(
                    cached_games,
                    f"NBA statistics could not be refreshed ({detail}). Showing the "
                    "last successfully saved game log.", cache_key,
                )

            raise RuntimeError(
                f"NBA statistics could not be downloaded ({detail}). Please retry."
            ) from error


def get_player_id(player_name):
    """
    Find an NBA player ID, ignoring accents and capitalization.
    """
    import unicodedata

    def normalize(name):
        name = unicodedata.normalize("NFKD", str(name))
        return "".join(
            char for char in name
            if not unicodedata.combining(char)
        ).casefold().strip()

    players_df = pd.read_csv("nba_players.csv")
    target = normalize(player_name)

    matches = players_df[
        players_df["full_name"].apply(normalize) == target
    ]

    if matches.empty:
        return None

    return int(matches.iloc[0]["id"])
