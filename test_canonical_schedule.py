import json
from datetime import date
from pathlib import Path

import pandas as pd
import pytest
import requests

import canonical_schedule as canonical
import espn_results
import nba_predictions as nba
from schedule_refresh import refresh_canonical_schedule

TODAY = date(2026, 12, 6)
SEASON = "2026-27"
HOME, AWAY = "1610612737", "1610612755"
NEW = "0022600390"
PLACEHOLDER = "0022601201"
START = "2026-12-05T00:30:00Z"
OTHER_START = "2026-12-06T00:30:00Z"


def game(game_id=NEW, when=START, status=1, text="", home=HOME, away=AWAY):
    return {
        "gameId": game_id, "gameDateTimeUTC": when,
        "gameStatus": status, "gameStatusText": text,
        "homeTeam": {"teamId": int(home), "score": 110},
        "awayTeam": {"teamId": int(away), "score": 101},
    }


def nba_fetch(*games, live=()):
    def fetch(url):
        if url == canonical.NBA_LIVE_URL:
            return {"scoreboard": {"gameDate": TODAY.isoformat(), "games": list(live)}}
        assert url == canonical.NBA_SCHEDULE_URL
        return {"leagueSchedule": {"seasonYear": SEASON, "gameDates": [{"games": list(games)}]}}
    return fetch


def event(event_id="401000001", when=START, final=False):
    return {
        "id": event_id, "date": when,
        "competitions": [{
            "status": {"type": {"name": "STATUS_FINAL" if final else "STATUS_SCHEDULED"}},
            "competitors": [
                {"homeAway": side, "team": {"displayName": canonical.NBA_TEAMS[team]["full_name"]},
                 **({"score": score, "winner": winner} if final else {})}
                for side, team, score, winner in (
                    ("home", HOME, "110", True), ("away", AWAY, "101", False)
                )
            ],
        }],
    }


def espn_fetch(*events):
    def fetch(day):
        return {"events": [e for e in events if pd.Timestamp(e["date"]).tz_convert(
            "America/New_York").date() == day]}
    return fetch


def refresh(path, nba_api, espn_api=None, apply=True):
    return refresh_canonical_schedule(
        path, TODAY, apply, SEASON, fetch=espn_api or espn_fetch(), nba_fetch=nba_api
    )


def test_inserts_missing_game_resolves_placeholder_and_replays(tmp_path):
    path = tmp_path / "schedule.csv"
    refresh(path, nba_fetch(game(PLACEHOLDER, OTHER_START, home="0", away="0")))
    official = nba_fetch(game(status=3), game(PLACEHOLDER, OTHER_START))
    espn_api = espn_fetch(event(final=True))
    preview = refresh(path, official, espn_api, apply=False)
    assert preview["inserted"] == [NEW] and preview["resolved"] == [PLACEHOLDER]
    assert NEW not in path.read_text()
    assert refresh(path, official, espn_api)["updated"]
    saved = nba._read_saved_schedule(path)
    matchups = nba._local_schedule(path, "2026-12-04")
    assert matchups.iloc[0][["game_id", "status"]].tolist() == [NEW, "final"]
    assert saved.set_index("gameId").loc[NEW, "espn_event_id"] == "401000001"
    bytes_after = path.read_bytes()
    assert refresh(path, official, espn_api)["status"] == "up_to_date"
    assert path.read_bytes() == bytes_after
    result = espn_results.reconcile_results(
        saved, date(2026, 12, 3), TODAY, fetch=espn_api
    )
    assert result.rows[["GAME_ID", "PTS"]].values.tolist() == [[NEW, 110], [NEW, 101]]


def test_ambiguous_espn_event_never_becomes_a_result(tmp_path):
    path = tmp_path / "schedule.csv"
    other = "0022600391"
    api = nba_fetch(game(), game(other, "2026-12-05T01:00:00Z"))
    espn_api = espn_fetch(event(final=True))
    outcome = refresh(path, api, espn_api)
    assert outcome["unscheduled"][0]["reason"] == "ambiguous official candidates"
    saved = nba._read_saved_schedule(path)
    assert saved["espn_event_id"].eq("").all()
    results = espn_results.reconcile_results(saved, date(2026, 12, 3), TODAY, fetch=espn_api)
    assert results.rows.empty
    assert len(results.unscheduled) == 1
    assert results.complete_through == date(2026, 12, 3)


def test_lifecycle_and_mapping_survive_reschedule_and_provider_outage(tmp_path):
    path = tmp_path / "schedule.csv"
    provider = espn_fetch(event())
    refresh(path, nba_fetch(game()), provider)
    refresh(path, nba_fetch(game(text="Postponed")), provider)
    assert nba._local_schedule(path, "2026-12-04").iloc[0]["status"] == "postponed"
    refresh(path, nba_fetch(game()), provider)
    assert nba._local_schedule(path, "2026-12-04").iloc[0]["status"] == "postponed"
    refresh(path, nba_fetch(game(when=OTHER_START)), provider)
    assert nba._local_schedule(path, "2026-12-05").iloc[0]["status"] == "scheduled"
    assert nba._read_saved_schedule(path).iloc[0]["espn_event_id"] == "401000001"
    refresh(path, nba_fetch(game(when=OTHER_START, status=2)), provider)
    assert nba._local_schedule(path, "2026-12-05").iloc[0]["status"] == "in_progress"
    refresh(path, nba_fetch(game(when=OTHER_START, status=3)), provider)

    def offline(_):
        raise espn_results.EspnUnavailable("offline")

    result = refresh(path, nba_fetch(game(when=OTHER_START)), offline)
    assert result["provider_warnings"]
    saved = nba._read_saved_schedule(path)
    assert saved.iloc[0]["gameStatus"] == "final"
    assert saved.iloc[0]["espn_event_id"] == "401000001"
    result = espn_results.reconcile_results(saved, date(2026, 12, 3), TODAY, fetch=offline)
    assert set(result.rows["GAME_ID"]) == {NEW}
    assert result.complete_through == date(2026, 12, 3)


def test_canceled_game_never_becomes_scheduled_on_live_overlay(tmp_path):
    path = tmp_path / "schedule.csv"
    refresh(path, nba_fetch(game(text="Canceled")))
    saved = nba._local_schedule(path, "2026-12-04")
    overlay = nba.overlay_live_schedule(saved, {NEW: game() | {"gameTimeUTC": START}}, "2026-12-04")
    assert overlay.iloc[0]["status"] == "canceled"


def test_failed_and_wrong_season_nba_feeds_leave_bytes_untouched(tmp_path):
    path = tmp_path / "schedule.csv"
    refresh(path, nba_fetch(game()))
    previous = path.read_bytes()

    def offline(_):
        raise requests.ConnectionError("offline")

    def wrong_season(url):
        payload = nba_fetch(game())(url)
        payload["leagueSchedule"]["seasonYear"] = "2025-26"
        return payload

    for fetch in (offline, wrong_season, nba_fetch(game(), game(when=OTHER_START))):
        result = refresh(path, fetch)
        assert result["status"] == "error"
        assert path.read_bytes() == previous


def page(day, *games):
    cards = []
    for game_row in games:
        card = dict(game_row)
        card["gameTimeUtc"] = card.pop("gameDateTimeUTC")
        cards.append({"cardData": card})
    props = {
        "hasError": False, "selectedDate": day.isoformat(),
        "allGamesInCurrentYear": {str(day.year): {day.isoformat(): len(cards)}},
        "gameCardFeed": {"modules": [{"cards": cards}]},
    }
    data = json.dumps({"props": {"pageProps": props}})
    return f'<script id="__NEXT_DATA__" type="application/json">{data}</script>'


def test_official_website_fallback_checks_page_date_and_game_count(tmp_path):
    path = tmp_path / "schedule.csv"

    def blocked(_):
        raise requests.ConnectionError("CDN unreachable")

    def website(day):
        return page(day, game(status=3)) if day == date(2026, 12, 4) else page(day)

    outcome = refresh_canonical_schedule(
        path, TODAY, True, SEASON, fetch=espn_fetch(event(final=True)), nba_fetch=blocked,
        page_fetch=website,
    )
    assert outcome["inserted"] == [NEW]
    assert nba._read_saved_schedule(path).iloc[0]["nba_source"] == "nba_games_page"
    with pytest.raises(ValueError, match="requested date"):
        canonical.page_games(website(TODAY), date(2026, 12, 4), SEASON)
    bad_count = website(date(2026, 12, 4)).replace('"2026-12-04": 1', '"2026-12-04": 2')
    with pytest.raises(ValueError, match="game count"):
        canonical.page_games(bad_count, date(2026, 12, 4), SEASON)

def test_postgres_migration_and_transactional_replay(tmp_path):
    pgserver = pytest.importorskip("pgserver")
    psycopg = pytest.importorskip("psycopg")
    server = pgserver.get_server(tmp_path / "postgres", cleanup_mode="delete")
    try:
        with psycopg.connect(server.get_uri(), autocommit=True) as conn:
            for role in ("anon", "authenticated"):
                conn.execute(f"CREATE ROLE {role} NOLOGIN")
            schema = Path(__file__).parent / "supabase"
            conn.execute((schema / "01_schema.sql").read_text(encoding="utf-8"))
            conn.execute((schema / "02_canonical_nba_games.sql").read_text(encoding="utf-8"))
            row = canonical.official_game(game(status=3), "nba_schedule")
            row["espn_event_id"] = "401000001"
            canonical.upsert_postgres(conn, [row])
            canonical.upsert_postgres(conn, [row])
            # Conflicting provider identity aborts the whole batch.
            other = canonical.official_game(game("0022600391"), "nba_schedule")
            with pytest.raises(psycopg.errors.UniqueViolation):
                canonical.upsert_postgres(conn, [other, {**other, "gameId": "0022600392",
                                                         "espn_event_id": "401000001"}])
            conn.execute("SET ROLE courtvision_app")
            assert conn.execute("SELECT game_id, status, espn_event_id FROM public.nba_games").fetchall() == [
                (NEW, "final", "401000001")
            ]
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                conn.execute("DELETE FROM public.nba_games")
            assert conn.execute("SELECT count(*) FROM public.prediction_history_all").fetchone() == (0,)
    finally:
        server.cleanup()
