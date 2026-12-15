from datetime import date, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

import slate_ingestion as slate
from test_canonical_schedule import espn_fetch, event, game, page


TODAY = date(2026, 12, 10)


def test_ingestion_prioritizes_fresh_receipts_and_retries_historical_gaps(monkeypatch):
    yesterday = TODAY - timedelta(days=1)
    older = TODAY - timedelta(days=6)
    unresolved = TODAY - timedelta(days=5)
    current = TODAY - timedelta(days=4)
    rows = [
        {"game_date": older, "ready": False, "reason": None},
        {"game_date": unresolved, "ready": True, "reason": "nba_verified_espn_unavailable"},
        {"game_date": current, "ready": True, "reason": "verified_nba_slate"},
        {"game_date": yesterday, "ready": True, "reason": "verified_nba_slate"},
        {"game_date": TODAY, "ready": True, "reason": "verified_nba_slate"},
    ]
    stamp = pd.Timestamp("2026-12-10T17:00:00Z")

    class Connection:
        def execute(self, sql, params=None):
            if "generate_series" in sql:
                return SimpleNamespace(fetchall=lambda: rows)
            if "clock_timestamp" in sql:
                return SimpleNamespace(fetchone=lambda: {"stamp": stamp})
            return SimpleNamespace(fetchall=lambda: rows[1:])

    # This synthetic calendar has no games, independent of the checked-in season.
    monkeypatch.setattr(slate, "verified_inventory", lambda *_: {})
    monkeypatch.setattr(slate, "note_day", lambda *_: pytest.fail("Dry run must not write"))
    report = slate.backfill(Connection(), older, TODAY, limit=4, refresh_recent=2,
                            nba_fetch=page, espn_fetch=espn_fetch())
    assert list(report["attempts"]) == [d.isoformat() for d in (TODAY, yesterday, older, unresolved)]
    assert all(attempt == "confirmed_no_games" for attempt in report["attempts"].values())


def test_official_slate_retains_evidence_while_unmapped_espn_event_is_quarantined():
    day = date(2026, 12, 4)
    nba_game = game(status=3)
    unmatched = event(when="2026-12-05T04:00:00Z", final=True)
    receipt, reason = slate.read_day(day, lambda d: page(d, nba_game), espn_fetch(unmatched))
    assert reason == "verified_nba_slate_unmapped_espn"
    assert "espn_event_id" not in receipt[1][nba_game["gameId"]]
