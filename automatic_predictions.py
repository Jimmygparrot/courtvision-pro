"""Generate immutable game-day predictions from verified PostgreSQL inputs."""

from collections import Counter
from dataclasses import dataclass
from datetime import timedelta, timezone
import json
import os
from uuid import uuid4

import pandas as pd
from psycopg.types.json import Jsonb
import requests

import canonical_schedule as canonical
import slate_ingestion
import worker_safety
import nba_predictions as nba
import nba_stats
import player_box_scores
import player_projection
import verified_player_stats as verified

BOARD_SOURCE = "NBA.com official game-day scoreboard"
HEARTBEAT_MAX_AGE = timedelta(minutes=45)


def enabled():
    return os.environ.get("COURTVISION_AUTOMATIC_PREDICTIONS", "").lower() == "true"


def official_board(day):
    return canonical.page_scoreboard(canonical.fetch_games_page(day), day, nba.CURRENT_SEASON)


@dataclass(frozen=True)
class Roster:
    players: dict
    sources: dict
    requests: int


def team_roster(team_id):
    url = f"https://www.nba.com/team/{team_id}/roster"
    response = requests.get(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://www.nba.com/"},
                            timeout=(5, 12))
    response.raise_for_status()
    data = canonical.NEXT_DATA.search(response.text)
    if data is None:
        raise ValueError("The NBA team page has no structured roster")
    team = json.loads(data[1])["props"]["pageProps"]["team"]
    if str(team["id"]) != team_id or not team["roster"]:
        raise ValueError("The official team roster is unavailable")
    rows = team["roster"]
    if any(str(p["TeamID"]) != team_id or str(p["SEASON"]) != nba.CURRENT_SEASON[:4] for p in rows):
        raise ValueError("The official team roster has a different team or season")
    return [{"personId": row["PLAYER_ID"], "name": row["PLAYER"]} for row in rows]


def official_roster(game, roster_cache=None, box=None):
    roster_cache = {} if roster_cache is None else roster_cache
    requests_made = 0
    if box is None:
        box, _ = player_box_scores.fetch_box(game)
        requests_made = 1
    if str(box["gameId"]) != game["game_id"] or canonical.status_for(box) != "scheduled":
        raise ValueError("The NBA roster page does not describe a scheduled game")
    result, sources = {}, {}
    for side in ("home", "away"):
        team = box[side + "Team"]
        team_id = str(team["teamId"])
        if team_id != game[side + "_team_id"]:
            raise ValueError("The NBA roster teams do not match the canonical game")
        lineup = box.get(side + "TeamPlayers") or team.get("players")
        inactive = {int(p["personId"]) for p in team.get("inactives", [])}
        sources[team_id] = "NBA.com game roster"
        if not lineup:
            sources[team_id] = "NBA.com team roster"
            if team_id not in roster_cache:
                roster_cache[team_id] = team_roster(team_id)
                requests_made += 1
            lineup = roster_cache[team_id]
        for player in lineup:
            pid = int(player["personId"])
            if pid in inactive or str(player.get("comment") or "").upper().startswith(("DNP", "DND", "NWT", "INACTIVE")):
                continue
            name = player.get("name") or " ".join(
                str(player.get(key) or "").strip() for key in ("firstName", "familyName")
            ).strip()
            if pid <= 0 or not name or pid in result:
                raise ValueError("The NBA roster contains an invalid or duplicate player")
            result[pid] = (team_id, name)
    return Roster(result, sources, requests_made)


def utc(value):
    return value.astimezone(timezone.utc).isoformat()


def team_inputs(connection, day, now):
    with connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        config = connection.execute("SELECT * FROM public.nba_reconciliation_config").fetchone()
        if not config or not config["enforce_canonical"] or not config["coverage_start"]:
            return None, "Team reconciliation is inactive"
        start = config["coverage_start"]
        if start > day:
            return None, "Team coverage starts after this game date"
        checked = {row["game_date"] for row in connection.execute(
            "SELECT game_date FROM public.nba_player_verified_days WHERE game_date >= %s AND game_date < %s",
            (start, day),
        ).fetchall()}
        if len(checked) != (day - start).days:
            return None, "Prior-day team coverage has unresolved dates"
        rows = connection.execute(
            """
            SELECT * FROM public.nba_prediction_team_inputs
            WHERE tipoff_utc >= %s AND tipoff_utc < %s
            ORDER BY tipoff_utc, game_id
            """, (verified.boundary(start), verified.boundary(day)),
        ).fetchall()
        if any(
            r["disputed"] or (r["status"] not in {"postponed","canceled"}
                              and (not r["reconciled_at"] or r["reconciled_at"] > now))
            for r in rows
        ):
            return None, "Prior-day canonical games still lack verified results"
        if slate_ingestion.installed(connection):
            # A current-season coverage window need not certify every off-season
            # calendar date to use a complete previous regular season.
            older = connection.execute(
                """
                SELECT g.* FROM public.nba_prediction_team_inputs g
                JOIN public.nba_schedule_readiness d
                  ON g.tipoff_utc >= d.et_start AND g.tipoff_utc < d.et_end AND d.ready
                WHERE substring(g.game_id,4,2)=%s AND g.tipoff_utc<%s
                  AND g.reconciled_at<=%s AND NOT g.disputed
                  AND g.status NOT IN ('canceled','postponed')
                ORDER BY g.tipoff_utc,g.game_id
                """, (nba.PREVIOUS_SEASON[2:4], verified.boundary(start), now),
            ).fetchall()
            prior = {
                r["game_id"]: r for r in [*older, *rows]
                if r["game_id"][3:5] == nba.PREVIOUS_SEASON[2:4]
                and r["reconciled_at"] and r["status"] not in {"canceled", "postponed"}
            }
            counts = Counter(r[key] for r in prior.values() for key in ("home_team_id", "away_team_id"))
            current = [r for r in rows if r["game_id"][3:5] != nba.PREVIOUS_SEASON[2:4]]
            rows = [*prior.values(), *current] if set(counts) == set(canonical.NBA_TEAMS) and all(
                count == 82 for count in counts.values()
            ) else current
    facts = [
        {"game_id": r["game_id"], "game_date": r["tipoff_utc"].astimezone(nba.EASTERN).date().isoformat(),
         "home_team_id": r["home_team_id"], "away_team_id": r["away_team_id"],
         "home_score": r["home_score"], "away_score": r["away_score"],
         "reconciled_at": utc(r["reconciled_at"]), "source": r["result_source"]}
        for r in rows if r["reconciled_at"] and r["status"] not in {"postponed","canceled"}
    ]
    facts.sort(key=lambda row: (row["game_date"], row["game_id"]))
    return {"facts": facts, "coverage_start": start.isoformat(),
            "coverage_through": (day - timedelta(days=1)).isoformat()}, None


def winner_prediction(game, exact_inputs, now, code_version):
    team_ids = (game["home_team_id"], game["away_team_id"])
    day = game["tipoff_utc"].astimezone(nba.EASTERN).date()
    facts = [r for r in exact_inputs["facts"] if r["game_date"] < day.isoformat() and r["game_id"][3:5] in {
        nba.CURRENT_SEASON[2:4], nba.PREVIOUS_SEASON[2:4]
    } and any(r[k] in team_ids for k in ("home_team_id", "away_team_id"))]
    seasons = {nba.CURRENT_SEASON[2:4]: [], nba.PREVIOUS_SEASON[2:4]: []}
    for r in facts:
        home_won = r["home_score"] > r["away_score"]
        for side, won in (("home", home_won), ("away", not home_won)):
            seasons[r["game_id"][3:5]].append(
                {"GAME_ID": r["game_id"], "TEAM_ID": r[side + "_team_id"],
                 "GAME_DATE": r["game_date"], "WL": "W" if won else "L"}
            )
    current, previous = (pd.DataFrame(seasons[s[2:4]]) for s in (nba.CURRENT_SEASON, nba.PREVIOUS_SEASON))
    ratings, _ = nba.team_strengths_for_date(current, previous, day)
    if any(team not in ratings for team in team_ids):
        return None
    matchup = {**game, "game_date": day.isoformat(),
               "home_team": canonical.NBA_TEAMS[team_ids[0]]["full_name"],
               "away_team": canonical.NBA_TEAMS[team_ids[1]]["full_name"]}
    result = nba.build_pregame_predictions(pd.DataFrame([matchup]), current, previous, now=now)
    if result.empty:
        return None
    row = result.iloc[0].to_dict()
    row["manifest"] = {
        "version": verified.digest(facts), "team_results": facts,
        "coverage_start": exact_inputs["coverage_start"], "coverage_through": exact_inputs["coverage_through"],
        "model_settings": {"intercept": nba.MODEL_INTERCEPT, "coefficient": nba.MODEL_COEFFICIENT},
        "as_of": utc(now), "code_version": code_version,
    }
    return row


def player_input(connection, game, player_id, team_id, name, now, code_version):
    sample = verified.read_sample(connection, player_id, nba.CURRENT_SEASON, now, pregame=True)
    day = game["tipoff_utc"].astimezone(nba.EASTERN).date()
    if sample.empty or not nba_stats.player_stats_verified(sample, now) or any(
        pd.Timestamp(value).date() >= day for value in sample["GAME_DATE"]
    ):
        return None
    minutes = player_projection.estimated_minutes(sample)
    values = player_projection.project(sample, minutes)
    facts = [
        {"game_id": str(r.Game_ID), "game_date": str(r.GAME_DATE),
         "team_id": str(r.TEAM_ID), "minutes": float(r.MIN),
         "points": int(r.PTS), "rebounds": int(r.REB), "assists": int(r.AST)}
        for r in sample.itertuples()
    ]
    return {
        "player_id": player_id, "team_id": team_id, "player_name": name,
        "model_version": player_projection.MODEL_VERSION, "projected_minutes": minutes, **values,
        "manifest": {"version": verified.digest(facts), "sample": facts,
                     "coverage_through": sample.attrs["coverage_through"], "sources": sample.attrs["stats_sources"],
                     "verified_at": sample.attrs["verified_at"], "code_version": code_version,
                     "as_of": utc(now), "participation": "Conditional on playing"},
    }


def db_now(connection):
    return connection.execute("SELECT clock_timestamp() AS stamp").fetchone()["stamp"]


def publish(connection, run_id, game, day, observed_at, winner, players):
    worker_safety.check_lease()
    inputs = {"source": BOARD_SOURCE, "game_status_source": "NBA.com game page", "observed_at": utc(observed_at),
              "tipoff_utc": utc(game["tipoff_utc"]), "game_id": game["game_id"],
              "teams": [game["home_team_id"], game["away_team_id"]]}
    if game.get("espn_observation"):
        inputs.update(source=game["nba_source"], game_status_source="ESPN scoreboard",
                      espn_event_id=game["espn_event_id"])
    for row in ([winner] if winner else []) + players:
        row["manifest"]["schedule"] = inputs
    with connection.transaction():
        return connection.execute(
            "SELECT public.publish_automatic_prediction(%s,%s,%s,%s,%s,%s,%s,%s,%s) AS result",
            (run_id, game["game_id"], game["tipoff_utc"], game["home_team_id"], game["away_team_id"],
             day, observed_at, Jsonb(winner) if winner else None, Jsonb(players)),
        ).fetchone()["result"]


def attempt(connection, game, run_id, day, board, observed_at, now, apply, code_version,
            inputs, input_problem, game_fetch, roster_fetch, sample_reader, existing):
    outcome = {"winner": "not_requested", "players": "not_requested", "players_written": 0}
    canonical_status = game["status"]
    old_winner, old_players, player_ready = existing
    if canonical_status != "scheduled" or not game["tipoff_utc"] or game["tipoff_utc"] <= now:
        reason = canonical_status if canonical_status != "scheduled" else "tipoff_passed"
        winner = "already_exists" if old_winner else (
            "missed_tipoff" if reason in {"tipoff_passed", "live", "final"} else reason
        )
        return {**outcome, "winner": winner, "players": "already_exists" if player_ready else reason}
    if old_winner and player_ready:
        return {**outcome, "winner": "already_exists", "players": "already_exists"}
    live = board.get(game["game_id"]) if board is not None else None
    if live is None:
        reason = "provider_unavailable" if board is None else "missing_official_game"
        return {**outcome, "winner": "already_exists" if old_winner else reason,
                "players": "already_exists" if player_ready else reason}
    try:
        official = canonical.official_game(live, "nba_games_page", nba.CURRENT_SEASON)
    except (AttributeError, KeyError, TypeError, ValueError):
        return {**outcome, "winner": "invalid_official_game", "players": "invalid_official_game"}
    state = canonical.status_for(live)
    if state != "scheduled":
        winner = "already_exists" if old_winner else "missed_tipoff" if state in {"live", "final"} else state
        return {**outcome, "winner": winner, "players": state}
    if (canonical.pairing(official) != (game["home_team_id"], game["away_team_id"])
            or not official["gameDateTimeUTC"]
            or pd.Timestamp(official["gameDateTimeUTC"]) != game["tipoff_utc"]):
        return {**outcome, "winner": "schedule_changed", "players": "schedule_changed"}

    try:
        if live.get("espn_event_id") and live["espn_event_id"] == game.get("espn_event_id"):
            game = {**game, "espn_observation": True}
            game_page = live
        else:
            outcome["game_page_requests"] = 1
            game_page, _ = game_fetch(game)
        detail = canonical.official_game(game_page, "nba_games_page", nba.CURRENT_SEASON)
    except (requests.RequestException, AttributeError, KeyError, TypeError, ValueError):
        return {**outcome, "winner": "already_exists" if old_winner else "game_status_unavailable",
                "players": "game_status_unavailable"}
    if detail["gameId"] != game["game_id"] or detail["gameStatus"] != "scheduled":
        return {**outcome, "winner": "already_exists" if old_winner else "status_conflict",
                "players": "status_conflict"}
    if (canonical.pairing(detail) != canonical.pairing(official)
            or detail["gameDateTimeUTC"] != official["gameDateTimeUTC"]):
        return {**outcome, "winner": "schedule_changed", "players": "schedule_changed"}

    if old_winner:
        outcome["winner"] = "already_exists"
    elif inputs is None:
        outcome.update(winner="team_coverage_incomplete", team_reason=input_problem)
    else:
        winner = winner_prediction(game, inputs, now, code_version)
        if not winner:
            outcome["winner"] = "team_history_missing"
        elif not apply:
            outcome["winner"] = "would_publish"
        else:
            result = publish(connection, run_id, game, day, observed_at, winner, [])
            outcome["winner"] = result.get("winner", result["state"])

    if player_ready:
        outcome["players"] = "already_exists"
        return outcome
    player_backend_active = connection.execute(
        "SELECT active FROM public.nba_player_stats_config"
    ).fetchone()["active"]
    if not player_backend_active:
        outcome["players"] = "player_backend_inactive"
        return outcome
    if db_now(connection) >= game["tipoff_utc"]:
        outcome["players"] = "tipoff_passed"
        return outcome
    try:
        roster = roster_fetch(game, game_page)
    except (requests.RequestException, ValueError, KeyError, TypeError):
        outcome["players"] = "roster_unavailable"
        return outcome
    outcome["roster_requests"] = roster.requests
    if not roster.players:
        outcome["players"] = "roster_unavailable"
        return outcome
    roster_observed = db_now(connection)
    roster_version = verified.digest(sorted(roster.players.items()))
    candidates, blocked = [], []
    for player_id, (team_id, name) in roster.players.items():
        if player_id in old_players:
            continue
        model = sample_reader(connection, game, player_id, team_id, name, now, code_version)
        if model:
            model["manifest"]["roster"] = {"version": roster_version, "observed_at": utc(roster_observed),
                                            "source": roster.sources[team_id], "team_id": team_id}
            candidates.append(model)
        else:
            blocked.append(player_id)
    outcome["unverified_player_ids"] = blocked
    if apply and candidates:
        result = publish(connection, run_id, game, day, observed_at, None, candidates)
        outcome["players_written"] = result.get("players_written", 0)
        if result["state"] != "ok":
            outcome["players"] = result["state"]
            return outcome
    outcome["players"] = ("player_coverage_incomplete" if blocked else
                          "would_publish" if not apply and candidates else
                          "published" if candidates else "already_exists")
    return outcome


RETRYABLE = {"provider_unavailable", "missing_official_game", "schedule_changed",
             "schedule_observation_expired", "team_coverage_incomplete", "team_history_missing",
             "roster_unavailable", "player_coverage_incomplete", "player_backend_inactive", "unknown",
             "invalid_official_game", "missed_tipoff", "not_pregame",
             "game_status_unavailable", "status_conflict"}


def run(connection, apply=False, *, code_version, board_fetch=official_board,
        game_fetch=player_box_scores.fetch_box, roster_fetch=None, sample_reader=player_input):
    roster_cache = {}
    roster_fetch = roster_fetch or (lambda game, page: official_roster(game, roster_cache, page))
    connection.autocommit = True
    run_id = uuid4()
    if apply:
        worker_safety.check_lease()
        if not connection.execute("SELECT active FROM public.nba_prediction_config").fetchone()["active"]:
            return {"run_id": None, "state": "failed", "error": "publication_inactive"}
        connection.execute("INSERT INTO public.nba_prediction_runs (run_id) VALUES (%s)", (run_id,))
    report = {"run_id": str(run_id), "games": {}, "board_requests": 0,
              "game_page_requests": 0, "roster_requests": 0}
    state = "failed"
    try:
        now = db_now(connection)
        day = now.astimezone(nba.EASTERN).date()
        games = connection.execute(
            """
            SELECT g.*, (p.game_id IS NOT NULL OR EXISTS (
                       SELECT 1 FROM public.predictions_recovered r WHERE r.game_id = g.game_id
                   )) AS winner_exists,
                   a.player_state IN ('published','already_exists') AS player_ready
            FROM public.nba_games g LEFT JOIN public.predictions p USING (game_id)
            LEFT JOIN public.nba_prediction_attempts a USING (game_id)
            WHERE g.tipoff_utc >= %s AND g.tipoff_utc < %s
            ORDER BY g.tipoff_utc,g.game_id
            """, (verified.boundary(day), verified.boundary(day + timedelta(days=1))),
        ).fetchall()
        todo = [g for g in games if g["status"] == "scheduled" and g["tipoff_utc"] > now
                and not (g["winner_exists"] and g["player_ready"])]
        board = {}
        observed_at = now
        has_schedule_evidence = slate_ingestion.installed(connection)
        slate_ready = not has_schedule_evidence
        if has_schedule_evidence:
            receipt = connection.execute(slate_ingestion.READY_SQL, (day,)).fetchone()
            slate_ready = bool(receipt and receipt["ready"] and
                               timedelta(0) <= now - receipt["verified_at"] < slate_ingestion.PUBLICATION_MAX_AGE)
            if slate_ready:
                board, observed_at = receipt["board"], receipt["verified_at"]
            else:
                board = None
            report["slate_verified_at"] = utc(observed_at) if slate_ready else None
            report["slate_ready"] = slate_ready
            if not slate_ready:
                report["slate_problem"] = (
                    "missing_dated_receipt" if not receipt else
                    receipt["reason"] if receipt["state"] != "verified" else
                    "canonical_inventory_mismatch" if not receipt["ready"] else
                    "stale_dated_receipt"
                )
        elif todo or not games:
            report["board_requests"] = 1
            try:
                board = board_fetch(day)
                observed_at = db_now(connection)
            except (requests.RequestException, ValueError, KeyError, TypeError):
                board = None
        inputs, problem = team_inputs(connection, day, now) if board and any(
            not game["winner_exists"] for game in todo
        ) else (None, None)
        for game in games:
            game_id = game["game_id"]
            players = {row["player_id"] for row in connection.execute(
                "SELECT player_id FROM public.nba_player_predictions WHERE game_id=%s", (game_id,),
            ).fetchall()} if game in todo and not game["player_ready"] else set()
            result = attempt(connection, game, run_id, day, board, observed_at, now, apply, code_version,
                             inputs, problem, game_fetch, roster_fetch, sample_reader,
                             (game["winner_exists"], players, game["player_ready"]))
            report["games"][game_id] = result
            for key in ("game_page_requests", "roster_requests"):
                report[key] += result.get(key, 0)
            if apply:
                worker_safety.check_lease()
                connection.execute(
                    """
                    INSERT INTO public.nba_prediction_attempts(game_id,run_id,winner_state,player_state,details)
                    VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT(game_id) DO UPDATE SET run_id=EXCLUDED.run_id, checked_at=EXCLUDED.checked_at,
                        winner_state=EXCLUDED.winner_state, player_state=EXCLUDED.player_state, details=EXCLUDED.details
                    WHERE nba_prediction_attempts.checked_at <= EXCLUDED.checked_at
                    """, (game_id, run_id, result["winner"], result["players"], Jsonb(result)),
                )
        known_ids = {game["game_id"] for game in games}
        if has_schedule_evidence:
            expected = (receipt["board"] or {}) if receipt and receipt["state"] == "verified" else {}
            report["unpublished_official_games"] = sorted(set(expected) - known_ids)
        else:
            report["unpublished_official_games"] = sorted(
                game_id for game_id, row in (board or {}).items()
                if game_id not in known_ids and canonical.status_for(row) == "scheduled"
            )
        incomplete = not slate_ready or board is None or report["unpublished_official_games"] or any(
            result["winner"] in RETRYABLE or result["players"] in RETRYABLE for result in report["games"].values()
        )
        state = "incomplete" if incomplete else "complete"
    except Exception as error:
        report["error"] = type(error).__name__
        state = "failed"
    except BaseException:
        state = "failed"
        report["error"] = "interrupted"
        raise
    finally:
        if apply:
            connection.execute(
                "UPDATE public.nba_prediction_runs SET finished_at=clock_timestamp(),state=%s,summary=%s "
                "WHERE run_id=%s AND state='running'",
                (state, Jsonb(report), run_id),
            )
    return {**report, "state": state}
