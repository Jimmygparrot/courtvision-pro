import pandas as pd
import pytest
from datetime import datetime, timedelta, timezone

import nba_stats


def use_test_cache(monkeypatch, tmp_path, verify_appearances=False):
    monkeypatch.setattr(
        nba_stats,
        "cache_path",
        lambda player_id, season: (
            tmp_path / season / f"{player_id}.csv"
        ),
    )
    nba_stats._failed_refresh_until.clear()
    nba_stats._empty_refresh_until.clear()
    nba_stats._validated_at.clear()
    nba_stats._last_successful_at.clear()
    if not verify_appearances:
        monkeypatch.setattr(nba_stats, "_verify_recent_appearances", lambda *args: None)


def test_stale_cache_survives_api_failure_and_failure_is_throttled(
    monkeypatch, tmp_path
):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(7, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    cached = pd.DataFrame({
        "Player_ID": [7],
        "GAME_ID": ["old-game"],
        "GAME_DATE": ["Nov 10, 2026"],
        "PTS": [12],
    })
    cached.to_csv(path, index=False)
    calls = []

    def fail(**kwargs):
        calls.append(kwargs)
        raise TimeoutError("NBA API unavailable")

    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", fail)

    first = nba_stats.get_player_games(7, nba_stats.CURRENT_SEASON)
    second = nba_stats.get_player_games(7, nba_stats.CURRENT_SEASON)

    assert first["GAME_ID"].tolist() == ["old-game"]
    assert first.attrs["refresh_error"]
    assert second["GAME_ID"].tolist() == ["old-game"]
    assert second.attrs["refresh_error"]
    assert len(calls) == 1
    assert pd.read_csv(path)["GAME_ID"].tolist() == ["old-game"]


def test_recent_file_with_old_game_data_refreshes_and_merges_atomically(
    monkeypatch, tmp_path
):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(8, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    pd.DataFrame({
        "Player_ID": [8, 8],
        "GAME_ID": ["old-game", "prior-game"],
        "GAME_DATE": ["Nov 10, 2026", "Nov 9, 2026"],
        "PTS": [12, 8],
    }).to_csv(path, index=False)

    class GameLog:
        def get_data_frames(self):
            return [pd.DataFrame({
                "Player_ID": [8, 8],
                "Game_ID": ["old-game", "new-game"],
                "GAME_DATE": ["Nov 10, 2026", "Nov 17, 2026"],
                "PTS": [13, 25],
            })]

    calls = []
    monkeypatch.setattr(
        nba_stats.playergamelog,
        "PlayerGameLog",
        lambda **kwargs: (calls.append(kwargs), GameLog())[1],
    )
    games = nba_stats.get_player_games(8, nba_stats.CURRENT_SEASON)

    assert games["GAME_ID"].tolist() == [
        "new-game",
        "old-game",
        "prior-game",
    ]
    assert games["PTS"].tolist() == [25, 13, 8]
    assert games.attrs["refresh_error"] is None
    assert len(calls) == 1
    assert pd.read_csv(path)["GAME_ID"].tolist() == [
        "new-game",
        "old-game",
        "prior-game",
    ]
    assert not path.with_name(f".{path.name}.tmp").exists()


def test_matching_latest_game_validates_cache_without_rewriting_or_repeating(
    monkeypatch, tmp_path
):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(11, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    cached = pd.DataFrame({
        "Player_ID": [11, 11],
        "Game_ID": ["latest", "prior"],
        "GAME_DATE": ["Nov 19, 2026", "Nov 17, 2026"],
        "PTS": [20, 12],
    })
    cached.to_csv(path, index=False)
    original_bytes = path.read_bytes()
    calls = []

    class GameLog:
        def get_data_frames(self):
            return [cached.copy()]

    def refresh(**kwargs):
        calls.append(kwargs)
        return GameLog()

    monkeypatch.setattr(
        nba_stats.playergamelog,
        "PlayerGameLog",
        refresh,
    )

    first = nba_stats.get_player_games(11, nba_stats.CURRENT_SEASON)
    second = nba_stats.get_player_games(11, nba_stats.CURRENT_SEASON)

    assert first["Game_ID"].tolist() == ["latest", "prior"]
    assert second["Game_ID"].tolist() == ["latest", "prior"]
    assert first.attrs["refresh_error"] is None
    assert len(calls) == 1
    assert path.read_bytes() == original_bytes


def test_padded_and_unpadded_game_ids_merge_as_one_game(
    monkeypatch, tmp_path
):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(12, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    pd.DataFrame({
        "Player_ID": [12, 12],
        "Game_ID": ["22600240", "22600200"],
        "GAME_DATE": ["Nov 15, 2026", "Nov 08, 2026"],
        "PTS": [16, 9],
    }).to_csv(path, index=False)

    cached = nba_stats.read_cached_games(12, nba_stats.CURRENT_SEASON)
    assert cached["Game_ID"].tolist() == ["0022600240", "0022600200"]

    class GameLog:
        def get_data_frames(self):
            return [pd.DataFrame({
                "Player_ID": [12, 12],
                "Game_ID": ["0022600245", "0022600240"],
                "GAME_DATE": ["Nov 16, 2026", "Nov 15, 2026"],
                "PTS": [9, 16],
            })]

    monkeypatch.setattr(
        nba_stats.playergamelog,
        "PlayerGameLog",
        lambda **kwargs: GameLog(),
    )
    games = nba_stats.get_player_games(
        12, nba_stats.CURRENT_SEASON, force_refresh=True
    )

    expected = ["0022600245", "0022600240", "0022600200"]
    assert games["Game_ID"].tolist() == expected
    saved = pd.read_csv(path, dtype={"Game_ID": str})
    assert saved["Game_ID"].tolist() == expected


def test_empty_refresh_keeps_existing_data_without_repeating_api_calls(
    monkeypatch, tmp_path
):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(10, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    pd.DataFrame({"GAME_ID": ["last-success"], "PTS": [18]}).to_csv(
        path,
        index=False,
    )
    pd.DataFrame({
        "Player_ID": [10],
        "GAME_ID": ["last-success"],
        "GAME_DATE": ["Nov 10, 2026"],
        "PTS": [18],
    }).to_csv(path, index=False)
    calls = []

    class EmptyLog:
        def get_data_frames(self):
            return [pd.DataFrame()]

    def empty(**kwargs):
        calls.append(kwargs)
        return EmptyLog()

    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", empty)
    first = nba_stats.get_player_games(10, nba_stats.CURRENT_SEASON)
    second = nba_stats.get_player_games(10, nba_stats.CURRENT_SEASON)

    assert first["GAME_ID"].tolist() == ["last-success"]
    assert "returned no current-season games" in first.attrs["refresh_error"]
    assert second["GAME_ID"].tolist() == ["last-success"]
    assert "returned no current-season games" in second.attrs["refresh_error"]
    assert len(calls) == 1
    assert pd.read_csv(path)["GAME_ID"].tolist() == ["last-success"]


def test_historical_cache_is_not_refreshed(monkeypatch, tmp_path):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(9, "2025-26")
    path.parent.mkdir(parents=True)
    pd.DataFrame({"Player_ID": [9], "GAME_ID": ["historical"]}).to_csv(
        path, index=False
    )

    def unexpected(**kwargs):
        raise AssertionError("Historical seasons should use local cache")

    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", unexpected)
    assert nba_stats.get_player_games(9, "2025-26")["GAME_ID"].tolist() == [
        "historical"
    ]


@pytest.mark.parametrize("ids", [[8], [7, 8], [None]])
def test_cache_with_wrong_or_missing_player_ids_is_rejected(monkeypatch, tmp_path, ids):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(7, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    pd.DataFrame({"Player_ID": ids}).to_csv(path, index=False)
    with pytest.raises(RuntimeError, match="mismatched player IDs"):
        nba_stats.read_cached_games(7, nba_stats.CURRENT_SEASON)


def test_wrong_player_api_response_is_not_cached(monkeypatch, tmp_path):
    use_test_cache(monkeypatch, tmp_path)

    class GameLog:
        def get_data_frames(self):
            return [pd.DataFrame({
                "Player_ID": [8], "GAME_DATE": ["Nov 20, 2026"], "PTS": [10],
            })]

    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", lambda **kw: GameLog())
    with pytest.raises(RuntimeError, match="could not be downloaded"):
        nba_stats.get_player_games(7, nba_stats.CURRENT_SEASON)
    assert not nba_stats.cache_path(7, nba_stats.CURRENT_SEASON).exists()


def test_game_log_without_player_identity_is_rejected(monkeypatch, tmp_path):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(7, "2025-26")
    path.parent.mkdir(parents=True)
    pd.DataFrame({"PTS": [10]}).to_csv(path, index=False)
    with pytest.raises(RuntimeError, match="missing player IDs"):
        nba_stats.read_cached_games(7, "2025-26")


def test_missing_older_appearance_is_merged_even_when_latest_matches(monkeypatch, tmp_path):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(7, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    cached = pd.DataFrame({
        "Player_ID": [7], "Game_ID": ["0022600002"],
        "GAME_DATE": ["Dec 05, 2026"], "PTS": [20],
    })
    cached.to_csv(path, index=False)
    live = pd.concat([cached, pd.DataFrame({
        "Player_ID": [7], "Game_ID": ["0022600001"],
        "GAME_DATE": ["Dec 02, 2026"], "PTS": [15],
    })], ignore_index=True)

    class GameLog:
        def get_data_frames(self):
            return [live]

    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", lambda **kw: GameLog())
    games = nba_stats.get_player_games(7, nba_stats.CURRENT_SEASON)
    assert games["Game_ID"].tolist() == ["0022600002", "0022600001"]
    assert nba_stats.player_stats_verified(games)
    assert pd.read_csv(path, dtype={"Game_ID": str})["Game_ID"].tolist() == [
        "0022600002", "0022600001"
    ]


def test_same_day_different_game_id_is_not_treated_as_older(monkeypatch, tmp_path):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(7, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    pd.DataFrame({
        "Player_ID": [7], "Game_ID": ["0022600002"],
        "GAME_DATE": ["Dec 05, 2026"], "PTS": [20],
    }).to_csv(path, index=False)

    class GameLog:
        def get_data_frames(self):
            return [pd.DataFrame({
                "Player_ID": [7], "Game_ID": ["0022600001"],
                "GAME_DATE": ["Dec 05, 2026"], "PTS": [15],
            })]

    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", lambda **kw: GameLog())
    games = nba_stats.get_player_games(7, nba_stats.CURRENT_SEASON)
    assert set(games["Game_ID"]) == {"0022600001", "0022600002"}
    assert nba_stats.player_stats_verified(games)


def test_verification_expires_at_refresh_interval():
    now = datetime.now(timezone.utc)
    games = pd.DataFrame()
    games.attrs["verified_at"] = (now - timedelta(minutes=15)).isoformat()
    assert not nba_stats.player_stats_verified(games, now=now)
    games.attrs["verified_at"] = (now - timedelta(minutes=14)).isoformat()
    assert nba_stats.player_stats_verified(games, now=now)


def test_refresh_failure_preserves_last_success_but_not_verification(monkeypatch, tmp_path):
    stamp = datetime.now(timezone.utc)

    class SameTick(datetime):
        @classmethod
        def now(cls, tz=None):
            return stamp.astimezone(tz).replace()

    monkeypatch.setattr(nba_stats, "datetime", SameTick)
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(7, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    cached = pd.DataFrame({
        "Player_ID": [7], "Game_ID": ["0022600001"],
        "GAME_DATE": ["Nov 11, 2026"], "PTS": [20],
    })
    cached.to_csv(path, index=False)

    class GameLog:
        def get_data_frames(self):
            return [cached]

    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", lambda **kw: GameLog())
    verified = nba_stats.get_player_games(7, nba_stats.CURRENT_SEASON)
    verified_stamp = verified.attrs["verified_at"]
    assert nba_stats.player_stats_verified(verified)
    def fail(**kwargs):
        raise TimeoutError("down")
    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", fail)
    stale = nba_stats.get_player_games(7, nba_stats.CURRENT_SEASON, force_refresh=True)
    assert stale.attrs["verified_at"] == verified_stamp
    assert stale.attrs["refresh_error"]
    assert not nba_stats.player_stats_verified(stale)


@pytest.mark.parametrize(("minutes", "missing"), [
    ("31:20", True), ("0:00", False), ("", False), (None, False),
])
def test_missing_team_game_is_checked_for_actual_player_appearance(
    monkeypatch, minutes, missing
):
    class Endpoint:
        def __init__(self, data):
            self.data = data

        def get_data_frames(self):
            return [self.data]

    monkeypatch.setattr(
        nba_stats.commonplayerinfo, "CommonPlayerInfo",
        lambda **kw: Endpoint(pd.DataFrame([{"PERSON_ID": 7, "TEAM_ID": 123}])),
    )
    monkeypatch.setattr(
        nba_stats.teamgamelog, "TeamGameLog",
        lambda **kw: Endpoint(pd.DataFrame([
            {"Game_ID": "0022600002", "GAME_DATE": "Dec 05, 2026"},
            {"Game_ID": "0022600001", "GAME_DATE": "Dec 02, 2026"},
        ])),
    )
    monkeypatch.setattr(
        nba_stats.boxscoretraditionalv3, "BoxScoreTraditionalV3",
        lambda **kw: Endpoint(pd.DataFrame([{
            "gameId": "0022600002", "teamId": 123, "personId": 7,
            "minutes": minutes,
        }])),
    )
    games = pd.DataFrame([{"Game_ID": "0022600001", "GAME_DATE": "Dec 02, 2026"}])
    if missing:
        with pytest.raises(ValueError, match="missing a confirmed appearance"):
            nba_stats._verify_recent_appearances(7, games, nba_stats.CURRENT_SEASON)
    else:
        nba_stats._verify_recent_appearances(7, games, nba_stats.CURRENT_SEASON)


def test_appearance_verification_failure_never_marks_cache_current(monkeypatch, tmp_path):
    use_test_cache(monkeypatch, tmp_path)
    path = nba_stats.cache_path(7, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    games = pd.DataFrame({
        "Player_ID": [7], "Game_ID": ["0022600001"],
        "GAME_DATE": ["Dec 02, 2026"], "PTS": [20],
    })
    games.to_csv(path, index=False)
    before = path.read_bytes()

    class GameLog:
        def get_data_frames(self):
            return [games]

    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", lambda **kw: GameLog())
    def missing(*args):
        raise ValueError("missing a confirmed appearance")
    monkeypatch.setattr(nba_stats, "_verify_recent_appearances", missing)
    result = nba_stats.get_player_games(7, nba_stats.CURRENT_SEASON)
    assert result.attrs["refresh_error"]
    assert not nba_stats.player_stats_verified(result)
    assert path.read_bytes() == before


def test_box_score_provider_failure_preserves_cache_unverified(monkeypatch, tmp_path):
    use_test_cache(monkeypatch, tmp_path, verify_appearances=True)
    path = nba_stats.cache_path(7, nba_stats.CURRENT_SEASON)
    path.parent.mkdir(parents=True)
    games = pd.DataFrame({
        "Player_ID": [7], "Game_ID": ["0022600001"],
        "GAME_DATE": ["Dec 02, 2026"], "PTS": [20],
    })
    games.to_csv(path, index=False)
    before = path.read_bytes()

    class Endpoint:
        def __init__(self, data):
            self.data = data

        def get_data_frames(self):
            return [self.data]

    monkeypatch.setattr(nba_stats.playergamelog, "PlayerGameLog", lambda **kw: Endpoint(games))
    monkeypatch.setattr(
        nba_stats.commonplayerinfo, "CommonPlayerInfo",
        lambda **kw: Endpoint(pd.DataFrame([{"PERSON_ID": 7, "TEAM_ID": 123}])),
    )
    monkeypatch.setattr(
        nba_stats.teamgamelog, "TeamGameLog",
        lambda **kw: Endpoint(pd.DataFrame([
            {"Game_ID": "0022600002", "GAME_DATE": "Dec 05, 2026"},
        ])),
    )
    def unavailable(**kwargs):
        raise TimeoutError("provider unavailable")
    monkeypatch.setattr(nba_stats.boxscoretraditionalv3, "BoxScoreTraditionalV3", unavailable)

    result = nba_stats.get_player_games(7, nba_stats.CURRENT_SEASON)
    assert "TimeoutError" in result.attrs["refresh_error"]
    assert not nba_stats.player_stats_verified(result)
    assert path.read_bytes() == before


@pytest.mark.parametrize(("person_ids", "valid"), [
    ([1, 2, 3, 4, 5], True),
    ([1, 2, 3, 4], False),
    ([1, 2, 3, 4, None], False),
])
def test_absent_player_requires_complete_identifiable_team_box_score(
    monkeypatch, person_ids, valid
):
    class Endpoint:
        def __init__(self, data):
            self.data = data

        def get_data_frames(self):
            return [self.data]

    monkeypatch.setattr(
        nba_stats.commonplayerinfo, "CommonPlayerInfo",
        lambda **kw: Endpoint(pd.DataFrame([{"PERSON_ID": 7, "TEAM_ID": 123}])),
    )
    monkeypatch.setattr(
        nba_stats.teamgamelog, "TeamGameLog",
        lambda **kw: Endpoint(pd.DataFrame([
            {"Game_ID": "0022600002", "GAME_DATE": "Dec 05, 2026"},
        ])),
    )
    monkeypatch.setattr(
        nba_stats.boxscoretraditionalv3, "BoxScoreTraditionalV3",
        lambda **kw: Endpoint(pd.DataFrame([
            {"gameId": "0022600002", "teamId": 123, "personId": person_id, "minutes": "20:00"}
            for person_id in person_ids
        ])),
    )
    if valid:
        nba_stats._verify_recent_appearances(7, pd.DataFrame(), nba_stats.CURRENT_SEASON)
    else:
        with pytest.raises(nba_stats.PlayerVerificationError):
            nba_stats._verify_recent_appearances(7, pd.DataFrame(), nba_stats.CURRENT_SEASON)

