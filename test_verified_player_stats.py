"""Box validation, backfill, and repeatable-read projection tests."""

from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
import threading

import pandas as pd
import psycopg
from psycopg.rows import dict_row
import pytest
import requests

import canonical_schedule
import nba_stats
from player_box_scores import BoxScoreError, fetch_box, seconds, verify_box
import verified_player_stats as stats

SEASON = "2026-27"
START = date(2026, 12, 1)
TODAY = date(2026, 12, 7)
NOW = datetime(2026, 12, 7, 13, tzinfo=timezone.utc)
TATUM, JOKIC, CURRY, TRADED = 1628369, 203999, 201939, 9997
BOS, DET, DEN, PHI, GSW, UTA = map(str, (1610612738, 1610612765, 1610612743, 1610612755, 1610612744, 1610612762))
TATUM_GAME, JOKIC_GAME, CURRY_GAME = "0022601201", "0022600328", "0022600326"


def identity(game_id=TATUM_GAME, day=5, home=DET, away=BOS):
    return {
        "game_id": game_id, "home_team_id": home, "away_team_id": away,
        "home_score": 103, "away_score": 117,
        "tipoff_utc": datetime(2026, 12, day + 1, tzinfo=timezone.utc),
    }


def provider_box(game, stars=None, inactive=None):
    stars, inactive = stars or {}, inactive or {}
    payload = {"gameId": game["game_id"], "gameStatus": 3, "period": 4}
    for index, side in enumerate(("home", "away"), 1):
        score = game[f"{side}_score"]
        starter, pts, reb, ast = stars.get(side, (index * 100 + 1, 20, 0, 0))
        players = []
        for i, player in enumerate([starter, *(index * 100 + j for j in range(2, 6))]):
            players.append({"personId": player, "statistics": {
                "minutes": "48:00", "points": pts if i == 0 else (score - pts - 60 if i == 4 else 20),
                "reboundsTotal": reb if i == 0 else 0, "assists": ast if i == 0 else 0,
            }})
        players.append({"personId": index * 100 + 9, "comment": "DNP - rest"})
        payload[side + "Team"] = {
            "teamId": int(game[f"{side}_team_id"]), "score": score, "players": players,
            "inactives": [{"personId": player_id} for player_id in inactive.get(side, [])],
        }
    return payload


def official(game, status=3):
    return canonical_schedule.official_game({
        "gameId": game["game_id"], "gameStatus": status, "gameDateTimeUTC": game["tipoff_utc"].isoformat(),
        "homeTeam": {"teamId": game["home_team_id"], "score": game["home_score"]},
        "awayTeam": {"teamId": game["away_team_id"], "score": game["away_score"]},
    }, "nba_games_page")


def test_complete_box_distinguishes_inactive_rest_and_played():
    game = identity()
    rows = {line["player_id"]: line for line in verify_box(
        game, provider_box(game, {"away": (TATUM, 27, 6, 6)}, {"home": [CURRY]})
    )}
    assert rows[TATUM]["stats"] == {"PTS": 27, "REB": 6, "AST": 6}
    assert rows[CURRY]["disposition"] == "did_not_play" and not rows[CURRY]["stats"]
    assert rows[109]["reason"] == "DNP - rest"


@pytest.mark.parametrize("failure", ("team", "identity", "partial", "nonfinal", "missing_stat"))
def test_rejects_wrong_or_partial_boxes(failure):
    game = identity()
    payload = provider_box(game)
    if failure == "team":
        payload["homeTeam"]["teamId"] = BOS
    elif failure == "identity":
        payload["gameId"] = JOKIC_GAME
    elif failure == "partial":
        payload["awayTeam"]["players"].pop(0)
    elif failure == "nonfinal":
        payload["gameStatus"] = 2
    else:
        payload["homeTeam"]["players"][0]["statistics"].pop("assists")
    with pytest.raises(BoxScoreError):
        verify_box(game, payload)


def test_transient_box_transport_error_retries_once(monkeypatch):
    import json

    game = identity()
    payload = provider_box(game)
    calls = []

    class Response:
        text = '<script id="__NEXT_DATA__" type="application/json">' + json.dumps(
            {"props": {"pageProps": {"game": payload}}}
        ) + "</script>"

        def raise_for_status(self):
            pass

    def get(url, **_):
        calls.append(url)
        if len(calls) == 1:
            raise requests.ConnectionError("fixture transient failure")
        return Response()

    monkeypatch.setattr(requests, "get", get)
    assert verify_box(game, fetch_box(game)[0])
    assert len(calls) == 2 and calls[0] == calls[1]


def test_official_box_minute_carry_preserves_exact_rotation():
    assert seconds("39:60") == seconds("40:00")
    with pytest.raises(BoxScoreError):
        seconds("39:61")
    game = identity()
    payload = provider_box(game)
    payload["awayTeam"]["players"][0]["statistics"]["minutes"] = "47:60"
    assert len(verify_box(game, payload)) == 12


def test_plan_is_bounded_and_reserves_capacity_for_revisions():
    games = [
        dict(identity(f"002260{index:04d}"), state="verified" if index == 20 else None,
             next_check_at=NOW if index == 20 else None, claim_until=NOW + timedelta(minutes=1) if index == 19 else None,
             game_date=TODAY - timedelta(days=1))
        for index in range(21)
    ]
    assert [g["game_id"] for g in stats.planned_games(games, NOW, 4)] == [
        "0022600018", "0022600017", "0022600000", "0022600020"
    ]


def test_legacy_snapshot_does_not_pass_verified_mode_after_cutover(monkeypatch):
    frame = pd.DataFrame({"PTS": [25]})
    frame.attrs["verified_at"] = NOW.isoformat()
    monkeypatch.setenv("COURTVISION_VERIFIED_PLAYER_STATS", "true")
    assert not nba_stats.player_stats_verified(frame, NOW)


def test_legacy_same_id_correction_and_parallel_players(monkeypatch, tmp_path):
    monkeypatch.setattr(nba_stats, "cache_path", lambda player, season: tmp_path / f"{player}.csv")
    monkeypatch.setattr(nba_stats, "_verify_recent_appearances", lambda *_: None)
    for player in (501, 502):
        pd.DataFrame([{"Player_ID": player, "Game_ID": TATUM_GAME, "GAME_DATE": "2026-12-05", "PTS": 22}]).to_csv(
            tmp_path / f"{player}.csv", index=False
        )
    barrier = threading.Barrier(2)

    def game_log(player_id, **_):
        barrier.wait(timeout=5)

        class Games:
            def get_data_frames(self):
                return [pd.DataFrame([{"Player_ID": player_id, "Game_ID": TATUM_GAME,
                                       "GAME_DATE": "2026-12-05", "PTS": 27}])]
        return Games()

    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", game_log)
    with ThreadPoolExecutor() as pool:
        loaded = list(pool.map(lambda player: nba_stats.get_player_games(player, SEASON, True), (501, 502)))
    assert [frame.iloc[0]["PTS"] for frame in loaded] == [27, 27]
    assert [nba_stats.read_cached_games(player, SEASON).iloc[0]["PTS"] for player in (501, 502)] == [27, 27]


@pytest.fixture(scope="module")
def postgres_server(tmp_path_factory):
    server = pytest.importorskip("pgserver").get_server(
        tmp_path_factory.mktemp("player_pg"), cleanup_mode="delete"
    )
    try:
        uri = server.get_uri()
        with psycopg.connect(uri, autocommit=True) as conn:
            for role in ("anon", "authenticated"):
                conn.execute(f"CREATE ROLE {role} NOLOGIN")
            for path in sorted((Path(__file__).parent / "supabase").glob("0[1234]_*.sql")):
                conn.execute(path.read_text(encoding="utf-8"))
        yield uri
    finally:
        server.cleanup()


@pytest.fixture
def postgres(postgres_server):
    with psycopg.connect(postgres_server, autocommit=True, row_factory=dict_row) as conn:
        conn.execute("""
            TRUNCATE public.nba_player_game_lines, public.nba_player_boxes, public.nba_player_coverage,
                public.nba_reconciliation_queue, public.nba_reconciliation_days, public.nba_games
        """)
        conn.execute("UPDATE public.nba_player_stats_config SET coverage_start=%s, active=true", (START,))
        for offset in range((TODAY - START).days):
            conn.execute("SELECT public.note_nba_reconciliation_day(%s,0)", (START + timedelta(days=offset),))
        yield conn


def role_connection(uri, role):
    conn = psycopg.connect(uri, autocommit=True, row_factory=dict_row)
    conn.execute("SET ROLE " + role)
    return conn


def run(uri, fetch, now=NOW, recheck_from=None, apply=True):
    with role_connection(uri, "courtvision_player_ingest") as conn:
        return stats.run(conn, SEASON, [TATUM, JOKIC, CURRY, TRADED], apply, now=now,
                         today=TODAY, fetch=fetch, recheck_from=recheck_from)


def sample(uri, player, now=NOW):
    with role_connection(uri, "courtvision_app") as conn:
        return stats.read_sample(conn, player, SEASON, now)


def test_postgres_backfill_revision_roster_changes_and_restart(postgres, postgres_server):
    games = [identity(), identity(JOKIC_GAME, 2, PHI, DEN), identity(CURRY_GAME, 1, GSW, UTA)]
    canonical_schedule.upsert_postgres(postgres, [official(g) for g in games])
    payloads = {
        TATUM_GAME: provider_box(games[0], {"away": (TATUM, 27, 6, 6), "home": (TRADED, 11, 3, 2)}),
        JOKIC_GAME: provider_box(games[1], {"away": (JOKIC, 18, 13, 11)}),
        CURRY_GAME: provider_box(games[2], {"away": (TRADED, 15, 5, 2)}, {"home": [CURRY]}),
    }
    calls = []

    def fetch(game):
        calls.append(game["game_id"])
        return payloads[game["game_id"]], "fixture NBA"

    assert sample(postgres_server, TATUM).empty
    assert set(run(postgres_server, fetch, apply=False)["game_outcomes"].values()) == {"would_verify"}
    assert postgres.execute("SELECT count(*) AS n FROM public.nba_player_boxes").fetchone()["n"] == 0
    report = run(postgres_server, fetch)
    assert report["requests"] == 3 and set(report["game_outcomes"].values()) == {"backfilled"}
    assert sample(postgres_server, TATUM).loc[0, ["PTS", "REB", "AST"]].tolist() == [27, 6, 6]
    jokic = sample(postgres_server, JOKIC)
    assert jokic.loc[0, ["PTS", "REB", "AST"]].tolist() == [18, 13, 11]
    assert jokic.attrs["coverage_through"] == "2026-12-06" and nba_stats.player_stats_verified(jokic, NOW)
    curry = sample(postgres_server, CURRY)
    assert curry.empty and nba_stats.player_stats_verified(curry, NOW)
    assert curry.attrs["stats_sources"] == ["fixture NBA"]
    assert postgres.execute(
        "SELECT disposition FROM public.nba_player_game_lines WHERE player_id=%s", (CURRY,)
    ).fetchone()["disposition"] == "did_not_play"
    assert sample(postgres_server, TRADED)["TEAM_ID"].tolist() == [DET, UTA]
    assert run(postgres_server, fetch)["requests"] == 0 and len(calls) == 6
    assert run(postgres_server, fetch, now=NOW + timedelta(minutes=1),
               recheck_from=date(2026, 12, 5))["game_outcomes"] == {TATUM_GAME: "unchanged"}
    previous = sample(postgres_server, TATUM, NOW + timedelta(minutes=1)).attrs["verified_at"]
    payloads[TATUM_GAME] = provider_box(games[0], {"away": (TATUM, 28, 7, 5), "home": (TRADED, 11, 3, 2)})
    after = NOW + timedelta(minutes=3)
    assert run(postgres_server, fetch, now=after, recheck_from=date(2026, 12, 5))["game_outcomes"] == {
        TATUM_GAME: "corrected"
    }
    resumed = sample(postgres_server, TATUM, after)
    assert resumed.loc[0, ["PTS", "REB", "AST"]].tolist() == [28, 7, 5]
    assert resumed.attrs["verified_at"] != previous and nba_stats.player_stats_verified(resumed, after)
    with role_connection(postgres_server, "courtvision_app") as app:
        with pytest.raises(psycopg.errors.InsufficientPrivilege):
            app.execute("DELETE FROM public.nba_player_game_lines")
    with role_connection(postgres_server, "courtvision_player_ingest") as worker:
        for table in ("nba_games", "predictions"):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                worker.execute(f"DELETE FROM public.{table}")


def test_postgres_outage_and_partial_box_withhold_until_recovery(postgres, postgres_server):
    game = identity()
    canonical_schedule.upsert_postgres(postgres, [official(game)])
    payload = provider_box(game, {"away": (TATUM, 27, 6, 6)})
    payload["awayTeam"]["players"].pop(0)
    assert run(postgres_server, lambda _: (payload, "fixture"))["game_outcomes"] == {TATUM_GAME: "unavailable"}
    assert not nba_stats.player_stats_verified(sample(postgres_server, TATUM), NOW)

    def outage(_):
        raise requests.ConnectionError("fixture outage")

    assert run(postgres_server, outage, now=NOW + timedelta(minutes=10))["requests"] == 0
    assert run(postgres_server, outage, now=NOW + timedelta(hours=1))["game_outcomes"] == {
        TATUM_GAME: "unavailable"
    }
    after = NOW + timedelta(hours=2)
    assert run(postgres_server, lambda _: (provider_box(game), "fixture"), now=after)["game_outcomes"] == {
        TATUM_GAME: "backfilled"
    }
    assert nba_stats.player_stats_verified(sample(postgres_server, TATUM, after), after)
    missing = identity("0022601222", 4, GSW, UTA)
    canonical_schedule.upsert_postgres(postgres, [official(missing, status=1)])
    assert sample(postgres_server, TATUM, after).attrs["uncovered_days"] == 1
    assert not nba_stats.player_stats_verified(sample(postgres_server, TATUM, after), after)
    canonical_schedule.upsert_postgres(postgres, [official(missing, status=1) | {"gameStatus": "postponed"}])
    assert nba_stats.player_stats_verified(sample(postgres_server, TATUM, after), after)


def test_postgres_game_lease_prevents_duplicate_provider_requests(postgres, postgres_server):
    canonical_schedule.upsert_postgres(postgres, [official(identity())])
    with role_connection(postgres_server, "courtvision_player_ingest") as first:
        candidate = stats.expected_games(first, SEASON, START, TODAY)[0]
        assert stats.claim(first, candidate, NOW, None) is not None
        with role_connection(postgres_server, "courtvision_player_ingest") as second:
            assert stats.claim(second, candidate, NOW, None) is None
        assert run(postgres_server, lambda _: pytest.fail("A leased box must not be fetched"))["requests"] == 0
