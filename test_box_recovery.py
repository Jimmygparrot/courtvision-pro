import pytest
import verified_player_stats as stats
from test_verified_player_stats import identity, provider_box


@pytest.mark.parametrize("problem", ["none", "time", "missing_time", "score", "wrong_team",
                                     "unfinished", "no_minutes", "duplicate", "disputed", "missing_score"])
def test_official_recovery_requires_independent_evidence(monkeypatch, problem):
    game = dict(identity(), disputed=False)
    data = provider_box(game)
    data["gameTimeUTC"] = game["tipoff_utc"].isoformat()
    team = data["homeTeam"]
    if problem == "time":
        data["gameTimeUTC"] = "2026-12-06T00:01:00Z"
    elif problem == "missing_time":
        del data["gameTimeUTC"]
    elif problem == "score":
        team["score"] += 1
    elif problem == "wrong_team":
        team["teamId"] += 1
    elif problem == "unfinished":
        data["gameStatus"] = 2
    elif problem == "no_minutes":
        team["players"][-1]["comment"] = ""
    elif problem == "duplicate":
        team["players"].append(team["players"][-1])
    elif problem == "disputed":
        game["disputed"] = True
    elif problem == "missing_score":
        game["home_score"] = None

    def fetch(g):
        assert problem not in ("disputed", "missing_score")
        return data, "NBA.com"

    monkeypatch.setattr(stats, "fetch_box", fetch)
    lines, source, error = stats.verified_rotation(game, {})
    if problem == "none":
        assert len(lines) == 12 and source == "NBA.com" and not error
    else:
        assert not lines and not source and error
