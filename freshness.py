"""Data freshness for the dashboard.

Answers, in one place, "how current is what the app is showing?":

* latest player statistics date (from the player CSVs the app reads);
* latest completed game results date, and the date through which every game
  is confirmed;
* last successful data update and last update error (from the status files
  the scheduled jobs commit);
* pending predictions, and how many are overdue.

The logic is plain functions so it can be tested without Streamlit; only
``render_freshness`` draws anything. Nothing here fabricates a date: anything
that cannot be determined is reported as unknown, and unknown counts as a
reason to warn rather than as "fine".
"""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

EASTERN = ZoneInfo("America/New_York")
PLAYER_CACHE_DIR = Path("data") / "nba_cache" / "2026-27"
REFRESH_STATUS = Path("data") / "refresh_status.json"
SETTLEMENT_STATUS = Path("data") / "settlement_status.json"

# The player source (sportsdataverse) normally lags about a day.
PLAYER_STALE_DAYS = 3
RESULTS_STALE_DAYS = 1
PENDING_STUCK_DAYS = 2

_DATE_FORMATS = ("%b %d, %Y", "%Y-%m-%d", "%m/%d/%Y")


def parse_date(value):
    """Parse the date formats found in the data files; None if unreadable."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value or "").strip().strip('"')
    for pattern in _DATE_FORMATS:
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        return None


def read_json(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def latest_player_game_date(cache_dir):
    """Newest GAME_DATE across the player CSVs, or None if there are none."""
    newest = None
    cache_dir = Path(cache_dir)
    if not cache_dir.is_dir():
        return None
    for path in cache_dir.glob("*.csv"):
        try:
            with path.open(encoding="utf-8", newline="") as handle:
                for row in csv.DictReader(handle):
                    when = parse_date(row.get("GAME_DATE"))
                    if when and (newest is None or when > newest):
                        newest = when
        except (OSError, csv.Error, UnicodeDecodeError):
            continue
    return newest


def summarize_pending(rows, today):
    """(total, overdue, stuck) for unresolved predictions.

    Overdue means the game date has passed; stuck means it passed more than
    ``PENDING_STUCK_DAYS`` days ago, long enough that settlement should have
    happened. Rows with an unreadable date count as overdue.
    """
    total = overdue = stuck = 0
    for row in rows or []:
        total += 1
        if row.get("disposition") == "postponed":
            continue
        when = parse_date(row.get("game_date"))
        if when is None or when < today:
            overdue += 1
        if when is None or when <= today - timedelta(days=PENDING_STUCK_DAYS):
            stuck += 1
    return total, overdue, stuck


@dataclass
class FreshnessReport:
    today: date
    player_latest: date | None = None
    results_latest: date | None = None
    results_confirmed_through: date | None = None
    durable_reconciliation: bool = False
    per_player_verification: bool = False
    last_update_utc: str | None = None
    last_settlement_utc: str | None = None
    pending_total: int | None = None
    pending_overdue: int | None = None
    pending_stuck: int | None = None
    errors: list = field(default_factory=list)
    warnings: list = field(default_factory=list)

    @property
    def outdated(self):
        return bool(self.warnings)


def _days(today, when):
    return (today - when).days


def build_report(root, today, results_attrs=None, pending_rows=None,
                 player_latest=None, per_player_verification=False, worker_run=None):
    """Assemble the report from files, loader metadata and pending rows.

    ``pending_rows`` is None when the database could not be read.
    """
    root = Path(root)
    report = FreshnessReport(today=today, per_player_verification=per_player_verification)
    refresh = read_json(root / REFRESH_STATUS) or {}
    settlement = read_json(root / SETTLEMENT_STATUS) or {}

    if not per_player_verification:
        stored_player = (refresh.get("player_stats") or {}).get("source_latest_game_date")
        report.player_latest = (
            player_latest or latest_player_game_date(root / PLAYER_CACHE_DIR)
            or parse_date(stored_player)
        )

    attrs = results_attrs or {}
    stored_team = refresh.get("team_results") or {}
    report.results_latest = (
        parse_date(attrs.get("latest_game_date"))
        or parse_date(stored_team.get("latest_game_date"))
    )
    durable = settlement.get("reconciliation")
    report.durable_reconciliation = isinstance(durable, dict)
    if report.durable_reconciliation:
        report.results_confirmed_through = parse_date(durable.get("results_confirmed_through"))
    else:
        report.results_confirmed_through = (
            parse_date(attrs.get("complete_through"))
            or parse_date(stored_team.get("complete_through"))
        )

    last = refresh.get("last_successful_update") or {}
    report.last_update_utc = last.get("utc")
    report.last_settlement_utc = (settlement.get("last_settlement") or {}).get("utc")
    report.errors = list(refresh.get("last_errors") or [])
    if settlement.get("last_error"):
        report.errors.append({"component": "settlement", **settlement["last_error"]})

    if worker_run is not None:
        stages = worker_run.get("stages", {})
        outcomes = stages.get("settlement", {})
        report.durable_reconciliation = True
        report.results_latest = parse_date(outcomes.get("results_through"))
        report.results_confirmed_through = parse_date(outcomes.get("confirmed_through"))
        report.last_settlement_utc = outcomes.get("checked_at")
        report.last_update_utc = worker_run.get("finished_at") if worker_run.get("state") == "complete" else None
        report.errors = []
        if worker_run.get("state") in {"failed", "incomplete", "unavailable", "not_started"}:
            report.warnings.append("The coordinated NBA worker needs attention.")

    if pending_rows is not None:
        (report.pending_total, report.pending_overdue,
         report.pending_stuck) = summarize_pending(pending_rows, today)

    _add_warnings(report)
    return report


def _add_warnings(report):
    today = report.today
    if not report.per_player_verification and report.player_latest is None:
        report.warnings.append(
            "The date of the latest player statistics could not be "
            "determined, so player analysis may be out of date.")
    elif report.player_latest is not None and _days(today, report.player_latest) >= PLAYER_STALE_DAYS:
        report.warnings.append(
            f"The newest cached player game is "
            f"{report.player_latest:%b} {report.player_latest.day}, "
            f"{report.player_latest.year} ({_days(today, report.player_latest)} "
            "days ago). Player statistics may be out of date.")

    through = report.results_confirmed_through
    if not report.durable_reconciliation:
        through = through or report.results_latest
    if through is None and report.durable_reconciliation:
        report.warnings.append("Reconciliation is still verifying the first day of game results.")
    elif through is None:
        report.warnings.append(
            "The date of the latest completed game results could not be "
            "determined, so predictions and their results may be out of date.")
    elif _days(today, through) > RESULTS_STALE_DAYS:
        report.warnings.append(
            f"Game results are confirmed only through {through:%b} "
            f"{through.day}, {through.year}. Newer games are not reflected "
            "in predictions or settlement yet.")

    if report.pending_stuck:
        report.warnings.append(
            f"{report.pending_stuck} prediction(s) from more than "
            f"{PENDING_STUCK_DAYS} days ago have no result yet.")
    if report.errors:
        report.warnings.append(
            "The last data update reported an error (details below).")


# --- display ------------------------------------------------------------------

def _fmt_date(value):
    return "Unknown" if value is None else f"{value:%b} {value.day}, {value.year}"


def _fmt_utc(value):
    when = None
    if value:
        try:
            when = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            when = None
    if when is None:
        return "Not recorded yet"
    local = when.astimezone(EASTERN)
    return f"{local:%b} {local.day}, {local.year} {local:%I:%M %p} ET".replace(" 0", " ")


def render_freshness(report):
    """Warnings first, then the dashboard in an expander."""
    import streamlit as st

    for message in report.warnings:
        st.warning(message, icon=":material/schedule:")
    label = "Data freshness" + (" (needs attention)" if report.outdated else "")
    with st.expander(label, expanded=False):
        first, second = st.columns(2)
        first.metric(
            "Player statistics through",
            "Per player" if report.per_player_verification else _fmt_date(report.player_latest),
            help="Select a player to see their verified coverage." if report.per_player_verification else None,
        )
        second.metric("Game results through", _fmt_date(report.results_latest),
                      help="The newest completed game the app has results for.")
        third, fourth = st.columns(2)
        third.metric("Results confirmed through",
                     _fmt_date(report.results_confirmed_through),
                     help="Every scheduled game up to this date is accounted for.")
        if report.pending_total is None:
            fourth.metric("Pending predictions", "Unavailable")
        else:
            fourth.metric(
                "Pending predictions", report.pending_total,
                delta=(f"{report.pending_overdue} past their game date"
                       if report.pending_overdue else None),
                delta_color="off")
        st.caption(f"Last successful data update: {_fmt_utc(report.last_update_utc)}")
        st.caption("Last prediction settlement: "
                   f"{_fmt_utc(report.last_settlement_utc)}")
        if report.errors:
            for error in report.errors:
                st.error(
                    f"{str(error.get('component', 'update')).replace('_', ' ').title()}: "
                    f"{error.get('message', 'Unknown error')} "
                    f"(first seen {_fmt_utc(error.get('first_seen_utc'))})")
        else:
            st.success("No update errors recorded.")
        st.caption(
            "Dates come from the data files this app is running on. Player "
            "statistics normally trail the latest games by about a day.")
