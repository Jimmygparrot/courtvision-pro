"""Replay the legacy opponent adjustment on authentic NBA regular-season logs."""
from pathlib import Path

import pandas as pd
import pytest

FIXTURE = Path(__file__).parent / "test_data" / "opponent_backtest"
STATS = ["pts", "reb", "ast"]
EXPECTED_MAE = {
    "baseline": (4.743, 1.953, 1.400, 6.255),
    "minutes": (4.718, 1.946, 1.393, 6.210),
    "opponent": (4.726, 1.946, 1.395, 6.223),
}


@pytest.fixture(scope="module")
def replay():
    player = pd.read_csv(FIXTURE / "player.csv.gz", dtype={"game_id": str})
    team = pd.read_csv(FIXTURE / "team.csv.gz", dtype={"game_id": str})
    assert len(player) == 26651 and len(team) == 2460
    assert team.game_id.nunique() == 1230 and team.team_id.nunique() == 30
    assert team.groupby("team_id").size().eq(82).all()
    assert team.groupby("game_id").size().eq(2).all()
    assert not team.duplicated(["game_id", "team_id"]).any()
    assert not player.duplicated(["game_id", "player_id"]).any()

    opponents = team.merge(team, on=["game_id", "game_date"], suffixes=("", "_allowed"))
    opponents = opponents[opponents.team_id.ne(opponents.team_id_allowed)]
    allowed = [f"{stat}_allowed" for stat in STATS]
    history = opponents.set_index("game_date").sort_index()
    assert not history[allowed].isna().any().any()
    player = player.merge(
        opponents[["game_id", "game_date", "team_id", "team_id_allowed"]],
        on=["game_id", "game_date", "team_id"], how="left", validate="many_to_one",
    )
    assert not player[["team_id_allowed", "min", *STATS]].isna().any().any()

    # Compute each baseline from exactly the 20 prior appearances.
    player = player.sort_values(["player_id", "game_date"]).reset_index(drop=True)
    players = player.groupby("player_id")
    assert (players.game_date.shift().fillna("") < player.game_date).all()
    prior = players[[*STATS, "min"]].shift()

    def last_mean(values, length):
        return (
            values.groupby(player.player_id).rolling(length).mean()
            .reset_index(level=0, drop=True)
        )

    long = last_mean(prior, 20)
    short = last_mean(prior["min"], 10)
    eligible = player.loc[long["min"].notna()].copy()
    baseline = long.loc[eligible.index, STATS]
    minutes = baseline.mul(short / long["min"], axis=0).loc[eligible.index]

    factors = []
    for day in sorted(eligible.game_date.unique()):
        through_yesterday = history.loc[history.index < day]
        defense = through_yesterday.groupby("team_id")[allowed].mean()
        assert len(defense) == 30 and defense.gt(0).all().all()
        ratio = defense.div(defense.mean()).set_axis(STATS, axis=1)
        factors.append(ratio.rename_axis("team_id_allowed").assign(game_date=day))
    defense = eligible[["game_date", "team_id_allowed"]].join(
        pd.concat(factors).set_index("game_date", append=True),
        on=["team_id_allowed", "game_date"], validate="many_to_one",
    )
    opponent = baseline * defense[STATS]
    replay = eligible[["player_id", "game_id", "team_id"]].copy()
    for name, stats in (
        ("baseline", baseline), ("minutes", minutes),
        ("opponent", opponent), ("actual", eligible[STATS]),
    ):
        replay[name] = stats.assign(pra=stats.sum(axis=1)).to_numpy().tolist()
    return replay


def test_real_backtest_has_complete_coverage(replay):
    assert len(replay) == 16491
    assert replay.player_id.nunique() == 448
    assert not replay.duplicated(["player_id", "game_id"]).any()
    assert replay.groupby("player_id").team_id.nunique().gt(1).any()


@pytest.mark.parametrize("component", range(4), ids=["PTS", "REB", "AST", "PRA"])
def test_real_backtest_compares_all_three_models(replay, component):
    actual = replay.actual.str[component]
    for model, expected in EXPECTED_MAE.items():
        projection = replay[model].str[component]
        assert projection.notna().all() and projection.ge(0).all()
        error = (projection - actual).abs().mean()
        assert error == pytest.approx(expected[component], abs=0.0005)


def test_pra_is_sum_of_components(replay):
    for model in ("baseline", "minutes", "opponent", "actual"):
        assert all(values[3] == pytest.approx(sum(values[:3])) for values in replay[model])
