"""Shared player projection math for the dashboard and automatic worker."""

import pandas as pd

MODEL_VERSION = "recent20-mean-minutes-adjusted-v1"


def estimated_minutes(games):
    valid = (pd.to_numeric(games["MIN"].head(10), errors="coerce").dropna()
             if games is not None and not games.empty else pd.Series(dtype=float))
    return max(15, min(48, round(valid.mean()) if not valid.empty else 35))


def project(games, minutes):
    if games is None or games.empty:
        return {"points": 0.0, "rebounds": 0.0, "assists": 0.0, "pra": 0.0}
    recent = games.head(20)
    played = pd.to_numeric(recent["MIN"], errors="coerce")
    valid = played[played > 0]
    factor = minutes / (float(valid.mean()) if not valid.empty else 35.0)
    values = {name: float(recent[field].mean()) * factor for name, field in (
        ("points", "PTS"), ("rebounds", "REB"), ("assists", "AST"),
    )}
    return {**values, "pra": sum(values.values())}
