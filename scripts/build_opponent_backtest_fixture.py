"""Rebuild the offline 2025-26 NBA Stats backtest inputs from public archives."""
import argparse
import hashlib
from pathlib import Path

import pandas as pd

ARCHIVES = {
    "player": (
        "5868538d96184c6a3dc37350a1a7200a57c81aba1a8860144b1dbe1d0c65ec00",
        ("player_id", "min"),
    ),
    "team": (
        "b9ff4a4c054d70f503549a8909e9da8a2c987d06ea9dd1e80ca5502bc9a49213",
        (),
    ),
}
RELEASES = "https://github.com/sportsdataverse/sportsdataverse-data/releases/download"
FIXTURE = Path(__file__).resolve().parents[1] / "test_data" / "opponent_backtest"


def build(downloads):
    FIXTURE.mkdir(parents=True, exist_ok=True)
    for kind, (digest, extra) in ARCHIVES.items():
        source = downloads / f"{kind}_game_logs_2026.csv"
        if hashlib.sha256(source.read_bytes()).hexdigest() != digest:
            raise ValueError(f"Unexpected archive for {source.name}")
        columns = ["game_id", "game_date", "team_id", "pts", "reb", "ast", *extra]
        logs = pd.read_csv(source, usecols=[*columns, "season_type"], dtype={"game_id": str})
        logs = logs.loc[logs.season_type.eq("regular-season"), columns]
        logs.sort_values(columns[:3]).to_csv(
            FIXTURE / f"{kind}.csv.gz", index=False, lineterminator="\n",
            compression={"method": "gzip", "mtime": 0},
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("downloads", type=Path, help=f"Source CSVs from {RELEASES}/nba_stats_{{player,team}}_game_logs/")
    build(parser.parse_args().downloads)
