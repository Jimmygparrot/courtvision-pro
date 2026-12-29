"""Read-only views of automatically saved prediction snapshots."""

from datetime import datetime, timedelta

import pandas as pd
import streamlit as st

import db
from automatic_predictions import HEARTBEAT_MAX_AGE
from nba_predictions import EASTERN, format_eastern_datetime
from verified_player_stats import boundary
from slate_ingestion import coordinated_enabled


@st.cache_data(ttl=30, show_spinner=False)
def coordinated_health():
    try:
        return db.read_worker_run() or {"state": "not_started"}
    except (db.HistoryUnavailable, db.psycopg.Error):
        return {"state": "unavailable"}


@st.cache_data(ttl=30, show_spinner=False)
def worker_health():
    with db.connect() as connection:
        connection.read_only = True
        active = connection.execute("SELECT active FROM public.nba_prediction_config").fetchone()["active"]
        latest = connection.execute(
            "SELECT started_at,state FROM public.nba_prediction_runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        return active, latest


def render_health():
    if coordinated_enabled():
        from scripts.check_worker_health import classify

        row = coordinated_health()
        state = classify(row, datetime.now(EASTERN)) if "started_at" in row else row["state"]
        if state in {"failed", "incomplete", "missed_run", "stuck_run", "not_started", "unavailable"}:
            st.warning("NBA worker status: " + state.replace("_", " "))
        if row.get("started_at"):
            st.caption("NBA workers last started " + format_eastern_datetime(row["started_at"]))
    try:
        active, latest = worker_health()
    except (db.HistoryUnavailable, db.psycopg.Error):
        st.warning("Automatic prediction health is unavailable.")
        return
    if not active:
        st.warning("Automatic prediction publication is inactive.")
    elif not latest:
        st.warning("The prediction worker has never reported a run.")
    elif datetime.now(EASTERN) - latest["started_at"] > HEARTBEAT_MAX_AGE:
        st.warning("The prediction worker missed its expected run window.")
    elif latest["state"] == "running" and datetime.now(EASTERN) - latest["started_at"] > timedelta(minutes=15):
        st.warning("The last prediction worker run did not finish in its expected window.")
    elif latest["state"] in {"failed", "incomplete"}:
        st.warning(f"The last automatic prediction run was {latest['state']}.")
    if latest:
        st.caption("Prediction worker last started " + format_eastern_datetime(latest["started_at"]))


@st.cache_data(ttl=30, show_spinner=False)
def winner_records(day):
    params = (boundary(day), boundary(day + timedelta(days=1)))
    with db.connect() as connection:
        connection.read_only = True
        records = connection.execute(
            "SELECT * FROM public.nba_automatic_winner_predictions "
            "WHERE canonical_tipoff >= %s AND canonical_tipoff < %s ORDER BY canonical_tipoff", params,
        ).fetchall()
        attempts = connection.execute(
            "SELECT g.game_id,a.winner_state,a.player_state FROM public.nba_games g "
            "JOIN public.nba_prediction_attempts a USING (game_id) "
            "WHERE g.tipoff_utc >= %s AND g.tipoff_utc < %s ORDER BY g.tipoff_utc", params,
        ).fetchall()
    return records, attempts


def render_winners():
    day = datetime.now(EASTERN).date() + timedelta(days=st.segmented_control(
        "Game day", [0, 1], format_func=lambda n: ("Today", "Tomorrow")[n], default=0,
    ) or 0)
    st.subheader(f"Automatic game predictions for {day:%B %d}")
    render_health()
    try:
        records, attempts = winner_records(day)
    except (db.HistoryUnavailable, db.psycopg.Error):
        st.warning("Saved automatic predictions could not be loaded.")
        return
    if records:
        st.dataframe(pd.DataFrame([
            {"Away": r["away_team"], "Home": r["home_team"], "Pick": r["predicted_winner"],
             "Win %": f"{r['win_probability']:.1%}", "Recorded (ET)": format_eastern_datetime(r["created_at"]),
             "Tipoff (ET)": format_eastern_datetime(r["canonical_tipoff"]),
             "Game status": r["canonical_status"], "Model": r["model_version"]}
            for r in records
        ]), hide_index=True, alt="Automatically saved pregame winner predictions")
    else:
        st.info("No automatic pregame predictions are saved for this date.")
    if attempts:
        with st.expander("Generation status"):
            st.dataframe(pd.DataFrame([
                {"Game ID": r["game_id"], "Winner": r["winner_state"].replace("_", " "),
                 "Player projections": r["player_state"].replace("_", " ")}
                for r in attempts
            ]), hide_index=True, alt="Prediction generation outcomes by game")


@st.cache_data(ttl=30, show_spinner=False)
def player_records(player_id, day):
    with db.connect() as connection:
        connection.read_only = True
        return connection.execute(
            """
            SELECT p.player_name, p.projected_minutes, p.points, p.rebounds, p.assists, p.pra,
                   p.created_at, g.status, g.away_team_id, g.home_team_id,
                   g.tipoff_utc AS canonical_tipoff
            FROM public.nba_player_predictions p JOIN public.nba_games g USING (game_id)
            WHERE p.player_id=%s AND g.tipoff_utc >= %s AND p.created_at < g.tipoff_utc
            ORDER BY g.tipoff_utc LIMIT 5
            """, (player_id, boundary(day)),
        ).fetchall()


def _projection_stats(row):
    # Keep all five figures visible on narrow screens without horizontal scrolling.
    values = (
        ("MIN", "Minutes", f"{row['projected_minutes']:g}"),
        ("PTS", "Points", f"{row['points']:.1f}"),
        ("REB", "Rebounds", f"{row['rebounds']:.1f}"),
        ("AST", "Assists", f"{row['assists']:.1f}"),
        ("PRA", "Points + rebounds + assists", f"{row['pra']:.1f}"),
    )
    cells = "".join(
        f'<div style="min-width:0;text-align:center">'
        f'<dt title="{label}" style="font-size:0.72rem;opacity:0.8">{short}</dt>'
        f'<dd style="margin:0;font-size:clamp(0.83rem,4vw,1.15rem);font-weight:600;'
        f'font-variant-numeric:tabular-nums">{value}</dd></div>'
        for short, label, value in values
    )
    return (
        '<dl aria-label="Projected player statistics" style="display:grid;'
        'grid-template-columns:repeat(5,minmax(0,1fr));margin:0;width:100%">'
        + cells + '</dl>'
    )


def render_player(player_id):
    with st.expander("Automatic player projections", expanded=True):
        try:
            rows = player_records(player_id, datetime.now(EASTERN).date())
        except (db.HistoryUnavailable, db.psycopg.Error):
            st.warning("Saved player projections could not be loaded.")
            return
        if not rows:
            st.info("No automatic pregame projection is saved for this player.")
            return
        from nba_api.stats.static import teams

        names = {str(team["id"]): team["full_name"] for team in teams.get_teams()}
        for row in rows:
            away = names.get(str(row["away_team_id"]), "Away team TBD")
            home = names.get(str(row["home_team_id"]), "Home team TBD")
            tipoff = format_eastern_datetime(row["canonical_tipoff"])
            status = str(row["status"] or "unknown").replace("_", " ").capitalize()
            with st.container(border=True):
                st.subheader(row["player_name"] or "Player projection", anchor=False)
                st.markdown(f"**{away} @ {home}**")
                st.caption(f"Tipoff · {tipoff} · {status}")
                st.markdown(_projection_stats(row), unsafe_allow_html=True)
                st.caption("Recorded " + format_eastern_datetime(row["created_at"]))
        st.caption("Projections assume the player takes the court.")
