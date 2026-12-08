"""Settlement of pending predictions. No real database is ever contacted."""
import json
from contextlib import contextmanager
from datetime import date, datetime, timezone

import pandas as pd
import pytest
from psycopg import errors

import db
import nba_predictions as nba
from scripts import settle_predictions as sp
from test_espn_results import team

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
TODAY = date(2026, 12, 3)
SECRET = "s3cret-database-password"


def pending_row(game_id, game_date, home, away, tipoff):
    return {
        "game_id": game_id, "game_date": game_date, "tipoff_utc": tipoff,
        "home_team_id": str(team(home)["id"]), "home_team": home,
        "away_team_id": str(team(away)["id"]), "away_team": away,
    }


# Dec 2: final long ago. Dec 3 game: final but tipoff + 90 min is in the future.
PENDING = [
    pending_row("0022600336", "2026-12-02", "ATL", "IND", "2026-12-03T01:00:00+00:00"),
    pending_row("0022600329", "2026-12-02", "BOS", "CHA", "2026-12-03T00:30:00+00:00"),
    pending_row("0022600337", "2026-12-03", "UTA", "HOU", "2026-12-04T02:00:00+00:00"),
    pending_row("0022600338", "2026-12-03", "GSW", "POR", "2026-12-03T11:00:00+00:00"),
]
STUCK = pending_row("0022600300", "2026-11-30", "DAL", "ORL",
                    "2026-12-01T01:00:00+00:00")


def results_frame(*games):
    """games: (game_id, home, away, winner_abbr)."""
    rows = []
    for game_id, home, away, winner in games:
        for side, other, venue in ((home, away, "vs."), (away, home, "@")):
            rows.append({
                "GAME_ID": game_id, "TEAM_ID": team(side)["id"],
                "MATCHUP": f"{side} {venue} {other}",
                "WL": "W" if side == winner else "L",
            })
    frame = pd.DataFrame(rows)
    frame.attrs.update(latest_game_date="2026-12-02",
                       complete_through="2026-12-02", warning=None)
    return frame


RESULTS = results_frame(
    ("0022600336", "ATL", "IND", "ATL"),
    ("0022600329", "BOS", "CHA", "BOS"),
    ("0022600338", "GSW", "POR", "POR"),  # final, but tipoff was < 90 min ago
)


class Recorder:
    def __init__(self):
        self.calls = []

    def __call__(self, winners, **kwargs):
        self.calls.append(dict(winners))
        return len(winners)


def run(apply=True, pending=PENDING, results=RESULTS, record=None, **kwargs):
    record = record if record is not None else Recorder()
    code, outcome = sp.run(
        apply, now=NOW, today=TODAY, load=lambda: results,
        read=lambda since: list(pending), record=record, env={}, **kwargs)
    return code, outcome, record


def test_only_games_that_are_final_and_past_the_90_minute_rule_are_settled():
    code, outcome, record = run()

    assert record.calls == [{
        "0022600336": str(team("ATL")["id"]),
        "0022600329": str(team("BOS")["id"]),
    }]
    assert outcome["settled"] == 2
    assert [i["game_id"] for i in outcome["too_early"]] == ["0022600338"]
    assert sorted(i["game_id"] for i in outcome["no_result"]) == ["0022600337"]
    assert code == sp.EXIT_OK


def test_a_dry_run_reads_and_plans_but_never_writes():
    def forbidden(winners, **kwargs):
        raise AssertionError("A dry run must not record results")

    code, outcome, _ = run(apply=False, record=forbidden)

    assert outcome["mode"] == "dry-run"
    assert outcome["eligible"] == 2 and outcome["settled"] == 0
    assert code == sp.EXIT_OK


def test_running_again_after_settlement_is_a_no_op():
    first, _, _ = run()
    remaining = [p for p in PENDING
                 if p["game_id"] not in {"0022600336", "0022600329"}]

    code, outcome, record = run(pending=remaining)

    assert record.calls == [] and outcome["settled"] == 0
    assert code == sp.EXIT_OK


def test_the_since_date_is_passed_to_the_database_query():
    seen = []
    code, outcome = sp.run(
        True, since="2026-12-02", now=NOW, today=TODAY, load=lambda: RESULTS,
        read=lambda since: seen.append(since) or [], record=Recorder(), env={})

    assert seen == ["2026-12-02"] and outcome["since"] == "2026-12-02"


def test_a_winner_that_is_not_one_of_the_teams_is_never_recorded():
    bad = results_frame(("0022600336", "ATL", "IND", "ATL"))
    bad.loc[:, "TEAM_ID"] = [team("NYK")["id"], team("CLE")["id"]]
    code, outcome, record = run(pending=[PENDING[0]], results=bad)

    assert record.calls == []
    assert [i["game_id"] for i in outcome["mismatch"]] == ["0022600336"]


def test_predictions_with_no_result_for_days_make_the_run_incomplete():
    code, outcome, record = run(pending=PENDING + [STUCK])

    assert outcome["stuck"] == 1  # the Nov 30 game, older than two days
    assert code == sp.EXIT_INCOMPLETE
    assert outcome["settled"] == 2  # the others were still settled


def test_database_outage_is_reported_and_nothing_is_written():
    def down(since):
        raise db.HistoryUnavailable("Could not connect to the prediction history database.")

    record = Recorder()
    code, outcome = sp.run(True, now=NOW, today=TODAY, load=lambda: RESULTS,
                           read=down, record=record, env={})

    assert code == sp.EXIT_ERROR
    assert "unavailable" in outcome["error"] and record.calls == []


def test_missing_results_are_an_error_not_a_guess():
    def broken():
        raise RuntimeError("Current-season NBA team results are unavailable")

    record = Recorder()
    code, outcome = sp.run(True, now=NOW, today=TODAY, load=broken,
                           read=lambda since: PENDING, record=record, env={})

    assert code == sp.EXIT_ERROR and record.calls == []
    assert "Settlement failed" in outcome["error"]


# --- status file -------------------------------------------------------------

def test_status_records_a_settlement_and_does_not_churn_on_quiet_runs(tmp_path):
    run(root=tmp_path, write_status=True)
    first = (tmp_path / sp.STATUS_JSON).read_text(encoding="utf-8")
    status = json.loads(first)
    assert status["last_settlement"]["games_settled"] == 2
    assert status["last_error"] is None

    quiet = [p for p in PENDING if p["game_id"] == "0022600337"]
    code, outcome, _ = run(pending=quiet, root=tmp_path, write_status=True)

    assert outcome["status_file_changed"] is False
    assert (tmp_path / sp.STATUS_JSON).read_text(encoding="utf-8") == first


def test_an_error_is_recorded_once_and_cleared_when_it_recovers(tmp_path):
    def down(since):
        raise db.HistoryUnavailable("down")

    def failing_run(now):
        return sp.run(True, now=now, today=TODAY, load=lambda: RESULTS,
                      read=down, record=Recorder(), env={}, root=tmp_path,
                      write_status=True)

    failing_run(NOW)
    first = (tmp_path / sp.STATUS_JSON).read_text(encoding="utf-8")
    _, again = failing_run(datetime(2026, 12, 3, 18, 0, tzinfo=timezone.utc))
    assert again["status_file_changed"] is False
    assert (tmp_path / sp.STATUS_JSON).read_text(encoding="utf-8") == first
    assert json.loads(first)["last_error"]["first_seen_utc"] == "2026-12-03T12:00:00Z"

    run(pending=[PENDING[2]], root=tmp_path, write_status=True)
    assert json.loads((tmp_path / sp.STATUS_JSON).read_text())["last_error"] is None


def test_a_dry_run_never_writes_the_status_file(tmp_path):
    run(apply=False, root=tmp_path, write_status=True)
    assert not (tmp_path / sp.STATUS_JSON).exists()


# --- through the real db module with a mocked connection ---------------------

class FakeResult:
    def __init__(self, rows=(), rowcount=0):
        self.rows, self.rowcount = list(rows), rowcount

    def fetchall(self):
        return self.rows

    def fetchone(self):
        return self.rows[0] if self.rows else None


class FakeConnection:
    """Records every statement; stands in for PostgreSQL."""

    def __init__(self, pending, reject=()):
        self.pending, self.reject = pending, set(reject)
        self.statements, self.read_only = [], None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    @contextmanager
    def transaction(self):
        yield

    def execute(self, sql, params=()):
        self.statements.append((" ".join(sql.split()), params))
        if "to_regclass('public.nba_schedule_readiness')" in sql:
            return FakeResult([{"allowed": True}])
        if sql.lstrip().upper().startswith("SELECT"):
            return FakeResult(self.pending)
        if params[2] in self.reject:
            raise errors.CheckViolation("completed_after_tipoff")
        return FakeResult(rowcount=1)


@pytest.fixture
def fake_db(monkeypatch):
    def install(pending=PENDING, reject=()):
        conn = FakeConnection(pending, reject)
        monkeypatch.setattr(db, "connect", lambda settings=None: conn)
        return conn
    return install


def test_apply_writes_only_result_columns_through_the_guarded_statement(fake_db):
    conn = fake_db()

    code, outcome = sp.run(True, now=NOW, today=TODAY, load=lambda: RESULTS,
                           env={})

    writes = [s for s in conn.statements if not s[0].startswith("SELECT")]
    assert len(writes) == 2
    for sql, params in writes:
        assert sql.startswith("UPDATE public.predictions SET actual_winner")
        assert "actual_winner IS NULL" in sql
        assert not any(word in sql.upper() for word in ("INSERT", "DELETE", "TRUNCATE", "DROP"))
        assert params[1] is None  # completed_at is the database's now()
    assert {p[2] for _, p in writes} == {"0022600336", "0022600329"}
    assert conn.read_only is True  # the pending read is read-only
    assert outcome["settled"] == 2


def test_dry_run_through_db_issues_no_write_statement(fake_db):
    conn = fake_db()

    sp.run(False, now=NOW, today=TODAY, load=lambda: RESULTS, env={})

    assert conn.statements
    assert all(s[0].startswith("SELECT") for s in conn.statements)


def test_a_row_the_database_rejects_does_not_stop_the_others(fake_db):
    conn = fake_db(reject={"0022600336"})

    code, outcome = sp.run(True, now=NOW, today=TODAY, load=lambda: RESULTS,
                           env={})

    assert outcome["settled"] == 1  # the other game still settled
    assert code in (sp.EXIT_OK, sp.EXIT_INCOMPLETE)


def test_dry_run_preview_lists_each_game_with_its_winner_and_writes_nothing():
    def forbidden(winners, **kwargs):
        raise AssertionError("A dry run must not record results")

    _, outcome, _ = run(apply=False, record=forbidden)
    text = sp.render(outcome)

    assert {g["game_id"]: g["winner"] for g in outcome["eligible_games"]} == {
        "0022600336": "ATL", "0022600329": "BOS"}
    assert "IND @ ATL  -> winner ATL" in text
    assert "nothing is written" in text


def test_the_preview_script_never_passes_apply():
    import re
    from pathlib import Path
    script = (Path(sp.ROOT) / "scripts" / "preview_settlement.ps1").read_text(
        encoding="utf-8")
    code = re.sub(r"<#.*?#>", "", script, flags=re.S)

    assert "apply" not in code.lower()
    assert "-AsSecureString" in code
    assert "settle_predictions.py" in code


def test_credentials_never_appear_in_output_or_json(monkeypatch, tmp_path):
    def boom(**kwargs):
        raise db.psycopg.OperationalError(f"password={SECRET} rejected")

    monkeypatch.setattr(db.psycopg, "connect", boom)
    monkeypatch.setattr(db, "load_settings", lambda *a, **k: db.DbSettings(
        host="h", port=5432, dbname="postgres", user="courtvision_app",
        password=SECRET, sslrootcert="system"))

    code, outcome = sp.run(True, now=NOW, today=TODAY, load=lambda: RESULTS,
                           env={})
    rendered = sp.render(outcome) + json.dumps(outcome, default=str)

    assert code == sp.EXIT_ERROR
    assert SECRET not in rendered
