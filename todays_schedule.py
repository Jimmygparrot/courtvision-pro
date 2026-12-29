import logging
import re
from datetime import datetime
from zoneinfo import ZoneInfo

import pandas as pd
import streamlit as st

EASTERN = ZoneInfo("America/New_York")
logger = logging.getLogger(__name__)
NO_GAMES_MESSAGE = "No NBA games scheduled today."
UNAVAILABLE_MESSAGE = (
    "Today's NBA schedule is temporarily unavailable. Please try again later."
)


def eastern_today():
    return datetime.now(EASTERN).date()


def format_tipoff(tipoff_utc):
    tipoff = pd.to_datetime(tipoff_utc, utc=True, errors="coerce")
    if pd.isna(tipoff):
        return "TBD"
    local = tipoff.tz_convert(EASTERN)
    return f"{local.hour % 12 or 12}:{local:%M} {local:%p} ET"


def fetch_schedule_rows(game_date):
    """Return (rows, error). Uses the project's existing schedule loader."""
    try:
        from nba_predictions import load_todays_matchups

        games, _source, _warning = load_todays_matchups(game_date)
    except Exception:
        logger.exception("Schedule lookup failed.")
        return [], True
    if games is None or games.empty:
        # An empty frame with a warning means the lookup itself failed.
        return [], bool(_warning and "could not be loaded" in _warning)

    return _schedule_rows(games), False


def find_player_matchup(player, now=None):
    """Return (matchup, schedule_unavailable) for the current Eastern date."""
    from nba_api.stats.static import teams
    from nba_predictions import load_todays_matchups
    from slate_ingestion import coordinated_enabled

    team_directory = teams.get_teams()
    team_names = {str(team["id"]): team["full_name"] for team in team_directory}
    team_id = str(player.get("team_id", ""))
    if team_id not in team_names:
        by_abbreviation = {team["abbreviation"]: str(team["id"]) for team in team_directory}
        by_name = {name: team_id for team_id, name in team_names.items()}
        team_id = by_abbreviation.get(
            str(player.get("team_abbreviation", "")).strip().upper(),
            by_name.get(player.get("team_name")),
        )
    if team_id is None:
        return None, False

    day = (pd.Timestamp.now(tz="UTC") if now is None else now).astimezone(EASTERN).date()
    if coordinated_enabled():
        import db

        try:
            rows, coverage = db.read_schedule_day(day)
        except (db.HistoryUnavailable, db.psycopg.Error):
            logger.exception("Canonical matchup schedule could not be read.")
            return None, True
        if not coverage or not coverage["ready"]:
            return None, True
        games = pd.DataFrame(rows)
    else:
        games, source, warning = load_todays_matchups(day)
        if source != "NBA scoreboard" or warning:
            return None, True
    if games.empty:
        return None, False

    # Read the clock after loading so a slow lookup cannot return a game at tipoff.
    cutoff = pd.Timestamp.now(tz="UTC") if now is None else now
    tipoffs = pd.to_datetime(games["tipoff_utc"], utc=True, errors="coerce")
    home_ids = games["home_team_id"].astype(str)
    away_ids = games["away_team_id"].astype(str)
    eligible = games.assign(tipoff_utc=tipoffs).loc[
        games["status"].eq("scheduled")
        & tipoffs.gt(cutoff)
        & tipoffs.dt.tz_convert(EASTERN).dt.date.eq(day)
        & (home_ids.eq(team_id) | away_ids.eq(team_id))
        & home_ids.isin(team_names)
        & away_ids.isin(team_names)
        & home_ids.ne(away_ids)
    ].sort_values("tipoff_utc")
    if eligible.empty:
        return None, False

    game = eligible.iloc[0]
    is_home = str(game["home_team_id"]) == team_id
    opponent_id = game["away_team_id"] if is_home else game["home_team_id"]
    return {
        "opponent": team_names[str(opponent_id)],
        "date": game["tipoff_utc"].tz_convert(EASTERN).strftime("%B %d, %Y at %I:%M %p ET"),
        "location": "Home" if is_home else "Away",
    }, False


def _schedule_rows(games):
    from nba_predictions import _display_team

    games = games.assign(
        _tipoff=pd.to_datetime(games["tipoff_utc"], utc=True, errors="coerce")
    ).sort_values("_tipoff", na_position="last")
    rows = [
        {
            "game_id": str(game.get("game_id", "")).zfill(10),
            "Away": _display_team(game.get("away_team_id"), game.get("away_team")),
            "Home": _display_team(game.get("home_team_id"), game.get("home_team")),
            "Tipoff": format_tipoff(game["tipoff_utc"]),
            "saved_status": game.get("status", ""),
            "saved_score": game.get("saved_score", ""),
        }
        for _, game in games.iterrows()
    ]
    return rows


# Keyed by date so it rolls over at midnight ET; short TTL picks up changes.
@st.cache_data(ttl=900, show_spinner=False)
def cached_saved_matchups(date_key):
    from nba_predictions import CURRENT_SEASON, ROOT, _game_status, _local_schedule
    from slate_ingestion import coordinated_enabled

    if not coordinated_enabled():
        return _local_schedule(ROOT / "data" / f"nba_schedule_{CURRENT_SEASON}.csv", date_key)
    import db

    try:
        rows, evidence = db.read_schedule_day(datetime.strptime(date_key, "%Y-%m-%d").date())
    except (db.HistoryUnavailable, db.psycopg.Error):
        return pd.DataFrame()
    from nba_api.stats.static import teams
    names = {str(t["id"]): t["full_name"] for t in teams.get_teams()}
    rows = [
        {**r, "away_team": names.get(str(r["away_team_id"])),
         "home_team": names.get(str(r["home_team_id"]))}
        for r in rows
    ]
    frame = pd.DataFrame([
        {**row, "status": _game_status(row["status"]),
         "saved_score": f"{row['away_score']}-{row['home_score']}" if row["away_score"] is not None
         and row["home_score"] is not None else ""}
        for row in rows
    ])
    frame.attrs["verified_date"] = bool(evidence and evidence["ready"])
    return frame


def cached_schedule_rows(date_key):
    games = cached_saved_matchups(date_key)
    return _schedule_rows(games) if not games.empty else []


def fetch_live_scoreboard(today):
    """Return {game_id: live game dict} from the NBA live scoreboard.

    Raises if the API fails or the board is not for `today` (ET), so stale
    games never appear and failures are never cached.
    """
    import requests
    from nba_api.live.nba.endpoints.scoreboard import ScoreBoard

    from canonical_schedule import fetch_games_page, page_scoreboard
    from nba_predictions import CURRENT_SEASON

    try:
        board = ScoreBoard(timeout=10).get_dict()["scoreboard"]
    except (requests.RequestException, ValueError) as error:
        logger.info("NBA live feed unavailable, trying NBA games page (%s).", type(error).__name__)
        return page_scoreboard(fetch_games_page(today), today, CURRENT_SEASON)
    if str(board.get("gameDate")) != today.isoformat():
        raise ValueError("stale scoreboard")
    games = board["games"]
    if not isinstance(games, list):
        raise ValueError("invalid scoreboard games")
    return {str(g["gameId"]).zfill(10): g for g in games}


# Short TTL dedupes calls across reruns and sessions; key rolls with the ET date.
@st.cache_data(ttl=30, show_spinner=False)
def cached_live_scoreboard(date_key):
    games = fetch_live_scoreboard(datetime.strptime(date_key, "%Y-%m-%d").date())
    return {"games": games, "updated": datetime.now(EASTERN)}


def _clock(raw):
    match = re.fullmatch(r"PT(\d+)M(\d+)(?:\.\d+)?S", str(raw or ""))
    return f"{int(match.group(1))}:{match.group(2)}" if match else ""


def game_state(live):
    """Return 'scheduled', 'live', 'halftime', 'final' or 'unknown'."""
    from canonical_schedule import status_for

    status = status_for(live)
    if status in {"postponed", "canceled"}:
        return status
    if status == "final":
        return "final"
    if status == "live":
        if "half" in str(live.get("gameStatusText", "")).lower():
            return "halftime"
        return "live"
    return "scheduled" if status == "scheduled" else "unknown"


def live_display(live, tipoff_text):
    """Return (score, status) strings for a game."""
    state = game_state(live)
    if state == "scheduled":
        return "", tipoff_text
    if state in {"postponed", "canceled"}:
        return "", state.capitalize()
    if state == "unknown":
        return "", "Status unavailable"
    score = f"{live['awayTeam'].get('score', 0)}-{live['homeTeam'].get('score', 0)}"
    period = int(live.get("period") or 0)
    if state == "final":
        return score, "Final" if period <= 4 else "Final/OT"
    if state == "halftime":
        return score, "Halftime"
    label = f"Q{period}" if period <= 4 else f"OT{period - 4 if period > 5 else ''}"
    return score, f"{label} {_clock(live.get('gameClock'))}".strip()


def build_display_rows(rows, live_games):
    out = []
    for row in rows:
        live = live_games.get(row["game_id"])
        if live:
            score, status = live_display(live, row["Tipoff"])
        else:
            status = {
                "final": "Final", "in_progress": "In progress",
                "postponed": "Postponed", "canceled": "Canceled", "unknown": "Status unavailable",
            }.get(row.get("saved_status"), row["Tipoff"])
            score = row.get("saved_score", "")
        out.append({
            "Away": row["Away"], "Home": row["Home"],
            "Score": score, "Status": status,
        })
    return out


def has_active_games(live_games):
    return any(game_state(g) in {"live", "halftime"} for g in live_games.values())


def _live_or_none(key):
    """Return (live data, warning). Falls back to the last good result."""
    try:
        data = cached_live_scoreboard(key)
        st.session_state["cv_live_last_good"] = (key, data)
        return data, None
    except Exception:
        logger.warning("Live scoreboard unavailable.", exc_info=True)
        last = st.session_state.get("cv_live_last_good")
        if last and last[0] == key:
            return last[1], "Live scores are delayed; showing the last update."
        return None, "Live scores are temporarily unavailable."


def _render_table(rows, data, warning):
    live_games = data["games"] if data else {}
    st.dataframe(
        build_display_rows(rows, live_games), hide_index=True, width="stretch",
        alt="Today's NBA games and live scores",
    )
    if warning:
        st.caption(warning)
    if data:
        st.caption(
            f"Last updated {data['updated']:%I:%M:%S %p} ET · Tipoffs in Eastern Time"
        )
    else:
        st.caption("Tipoff times shown in Eastern Time (ET).")
    return has_active_games(live_games)


def render_todays_schedule():
    st.subheader("Today's NBA Schedule")

    @st.fragment(run_every=60)
    def body():
        from nba_predictions import overlay_live_schedule
        from slate_ingestion import coordinated_enabled

        today = eastern_today()
        data, warning = _live_or_none(today.isoformat())
        live_games = data["games"] if data else {}
        if live_games:
            try:
                try:
                    saved = cached_saved_matchups(today.isoformat())
                except (OSError, KeyError, ValueError):
                    saved = pd.DataFrame()
                games = overlay_live_schedule(saved, live_games, today)
                rows = _schedule_rows(games)
                from nba_predictions import _game_status
                from canonical_schedule import status_for

                status_by_id = games.set_index("game_id")["status"]
                data = {**data, "games": {
                    key: game for key, game in live_games.items()
                    if status_by_id.get(key) == _game_status(status_for(game))
                }}
            except (KeyError, TypeError, ValueError):
                logger.exception("Live scoreboard has invalid game data.")
                data = None
                warning = "Live scores are temporarily unavailable."
                rows = []
        else:
            rows = []
        if not rows and coordinated_enabled():
            saved = cached_saved_matchups(today.isoformat())
            if saved.empty:
                st.write(NO_GAMES_MESSAGE if saved.attrs.get("verified_date") else UNAVAILABLE_MESSAGE)
                return
            rows = _schedule_rows(saved)
            if not saved.attrs.get("verified_date"):
                warning = "The saved date still has unverified schedule coverage."
        if not rows:
            try:
                rows = cached_schedule_rows(today.isoformat())
            except (OSError, KeyError, ValueError, pd.errors.ParserError,
                    pd.errors.EmptyDataError):
                logger.exception("Saved schedule could not be read.")
                if data is None:
                    st.info(UNAVAILABLE_MESSAGE)
                    return
            if rows and data is not None and not live_games and not warning:
                warning = "No games returned by the live scoreboard; showing the saved schedule."
        if rows:
            _render_table(rows, data, warning)
        elif data is None or warning:
            st.info(UNAVAILABLE_MESSAGE)
        else:
            st.write(NO_GAMES_MESSAGE)

    body()
