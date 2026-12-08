"""PostgreSQL access for the cumulative prediction history.

Connects as the restricted ``courtvision_app`` role through the Supabase session
pooler with ``sslmode=verify-full``. Credentials come from environment variables
(local) or Streamlit secrets (cloud) and are never logged. There is no SQLite
fallback: any connection or database failure raises ``HistoryUnavailable``.

Environment variable (or ``[postgres]`` secret key):
    COURTVISION_DB_HOST          (host)         pooler host name
    COURTVISION_DB_PORT          (port)         default 5432 (session pooler)
    COURTVISION_DB_NAME          (dbname)       default postgres
    COURTVISION_DB_USER          (user)         courtvision_app[.<project-ref>]
    COURTVISION_DB_PASSWORD      (password)
    COURTVISION_DB_SSLROOTCERT   (sslrootcert)  path to the CA certificate, or "system"
    COURTVISION_DB_SSLROOTCERT_PEM (sslrootcert_pem)  CA certificate text (alternative)
"""
import hashlib
import logging
import os
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import psycopg
from psycopg import errors
from psycopg.rows import dict_row

logger = logging.getLogger("courtvision.db")

APP_ROLE = "courtvision_app"
ENV_PREFIX = "COURTVISION_DB_"
CONNECT_TIMEOUT_SECONDS = 10
DUPLICATE_MESSAGE = "duplicate game across predictions and predictions_recovered"


class HistoryUnavailable(RuntimeError):
    """The PostgreSQL prediction history cannot be used right now.

    ``category`` (when known) names the kind of failure; see CATEGORY_HINTS.
    """

    def __init__(self, message="", category=None):
        super().__init__(message)
        self.category = category


# Fixed, secret-free explanations. Raw driver messages are never surfaced
# because they can contain addresses and, in some setups, other connection data.
CATEGORY_HINTS = {
    "configuration": "A required database setting is missing or invalid.",
    "dns": "The host name could not be resolved. Check the host setting for "
           "typos, quotes or stray characters.",
    "network": "The host resolved but could not be reached (refused, "
               "unreachable or blocked). GitHub-hosted runners have no IPv6, so "
               "use the IPv4 pooler host (*.pooler.supabase.com), not a direct "
               "db.<project-ref>.supabase.co host.",
    "timeout": "The connection attempt timed out. The host may be wrong, "
               "blocked by a firewall, or overloaded.",
    "ssl_certificate": "The CA certificate could not be read. The certificate "
                       "setting must contain the complete PEM text with its "
                       "original line breaks.",
    "ssl_verification": "TLS was refused or the server certificate was not "
                        "trusted by the configured CA certificate, or its name "
                        "does not match the host. Verification stays on; use "
                        "the matching Supabase CA and the exact pooler host.",
    "username": "The pooler did not recognise the user. On the pooler it must "
                "look like courtvision_app.<project-ref>.",
    "authentication": "The database rejected the credentials. Check the "
                      "courtvision_app password.",
    "unknown": "The connection failed for a reason that could not be "
               "classified safely.",
}

_CLASSIFIERS = (
    ("ssl_certificate", ("could not read root certificate",
                         "root certificate file", "pem lib", "bad base64",
                         "no certificate or crl found")),
    ("ssl_verification", ("certificate verify failed", "ssl error",
                          "tlsv1 alert", "ssl routines", "server certificate",
                          "does not support ssl", "ssl is not enabled",
                          "certificate")),
    ("username", ("tenant or user not found", "tenant/user", "no tenant identifier",
                  "enoidentifier", "enotfound", "role")),
    ("authentication", ("password authentication failed",
                        "authentication failed", "scram", "no password supplied")),
    ("dns", ("failed to resolve host", "could not translate host name",
             "name or service not known", "temporary failure in name resolution",
             "getaddrinfo", "nodename nor servname")),
    ("timeout", ("timeout expired", "timed out", "timeout")),
    ("network", ("connection refused", "network is unreachable",
                 "no route to host", "could not connect", "is the server running",
                 "pg_hba.conf", "ssl connection has been closed",
                 "connection reset", "server closed the connection")),
)


def classify_connection_error(error):
    """Return a category name for a psycopg connection error.

    Only the category is used afterwards; the original text is discarded.
    """
    text = " ".join(str(error).lower().split())
    state = getattr(error, "sqlstate", None) or getattr(
        getattr(error, "diag", None), "sqlstate", None)
    if isinstance(error, psycopg.errors.ConnectionTimeout):
        return "timeout"
    if state == "28P01":
        return "authentication"
    for category, needles in _CLASSIFIERS:
        for needle in needles:
            if needle not in text:
                continue
            # "role" alone is too generic: only a missing role counts.
            if category == "username" and needle == "role" and (
                    "does not exist" not in text):
                continue
            return category
    return "unknown"


def _unavailable(category):
    return HistoryUnavailable(
        f"Could not connect to the prediction history database "
        f"[{category}]. {CATEGORY_HINTS[category]}",
        category=category,
    )


@dataclass(frozen=True)
class DbSettings:
    host: str
    port: int
    dbname: str
    user: str
    password: str = field(repr=False)
    sslrootcert: str

    def __repr__(self):
        return (
            f"DbSettings(host={self.host!r}, port={self.port}, "
            f"dbname={self.dbname!r}, user={self.user!r}, password=<hidden>)"
        )


def _streamlit_secrets():
    try:
        import streamlit as st

        return dict(st.secrets.get("postgres", {}))
    except Exception:
        return {}


def _write_pem(pem):
    digest = hashlib.sha256(pem.encode("utf-8")).hexdigest()[:16]
    path = Path(tempfile.gettempdir()) / f"courtvision_pg_root_{digest}.crt"
    if not path.exists() or path.read_text(encoding="utf-8") != pem:
        path.write_text(pem, encoding="utf-8")
    return str(path)


def load_settings(environ=None, secrets=None, *, role=APP_ROLE, prefix=ENV_PREFIX):
    """Build validated settings; error messages never include secret values."""
    environ = os.environ if environ is None else environ
    secrets = _streamlit_secrets() if secrets is None else secrets

    def get(key):
        value = environ.get(prefix + key.upper())
        if value in (None, ""):
            value = secrets.get(key)
        return None if value in (None, "") else str(value).strip()

    missing = [k for k in ("host", "user", "password") if not get(k)]
    if missing:
        raise HistoryUnavailable(
            "Prediction history database is not configured "
            f"(missing: {', '.join(missing)}).", category="configuration"
        )

    user = get("user")
    if user != role and not user.startswith(role + "."):
        raise HistoryUnavailable(
            f"Refusing to connect: the database user must be the restricted "
            f"'{role}' role.", category="username"
        )

    try:
        port = int(get("port") or 5432)
    except ValueError:
        raise HistoryUnavailable(
            "Database port must be a number.", category="configuration"
        ) from None

    rootcert = get("sslrootcert")
    pem = get("sslrootcert_pem")
    if not rootcert and pem:
        rootcert = _write_pem(pem)
    if not rootcert:
        raise HistoryUnavailable(
            "A CA certificate is required for verify-full TLS "
            "(set sslrootcert or sslrootcert_pem).", category="ssl_certificate"
        )
    if rootcert != "system" and not Path(rootcert).is_file():
        raise HistoryUnavailable(
            "The configured CA certificate file was not found.",
            category="ssl_certificate",
        )

    return DbSettings(
        host=get("host"),
        port=port,
        dbname=get("dbname") or get("name") or "postgres",
        user=user,
        password=get("password"),
        sslrootcert=rootcert,
    )


def connect(settings=None):
    settings = settings or load_settings()
    try:
        return psycopg.connect(
            host=settings.host,
            port=settings.port,
            dbname=settings.dbname,
            user=settings.user,
            password=settings.password,
            sslmode="verify-full",
            sslrootcert=settings.sslrootcert,
            connect_timeout=CONNECT_TIMEOUT_SECONDS,
            application_name="courtvision-pro",
            prepare_threshold=None,
            row_factory=dict_row,
        )
    except psycopg.Error as error:
        category = classify_connection_error(error)
        logger.warning("Database connection failed: %s (%s)",
                       type(error).__name__, category)
        raise _unavailable(category) from None


def _fail(error):
    logger.warning("Database operation failed: %s (%s)", type(error).__name__,
                   getattr(error, "sqlstate", None))
    raise HistoryUnavailable(
        "The prediction history database returned an error."
    ) from None


INSERT_SQL = """
    INSERT INTO public.predictions (
        game_id, game_date, tipoff_utc, home_team_id, home_team,
        away_team_id, away_team, predicted_winner,
        home_win_probability, away_win_probability,
        win_probability, created_at, model_version, rating_source
    ) VALUES (%s, %s::date, %s::timestamptz, %s, %s, %s, %s, %s, %s, %s, %s,
              %s::timestamptz, %s, %s)
    ON CONFLICT DO NOTHING
"""

RESULT_SQL = """
    UPDATE public.predictions
    SET actual_winner = %s, completed_at = COALESCE(%s::timestamptz, now())
    WHERE game_id = %s AND actual_winner IS NULL
      AND (home_team_id = %s OR away_team_id = %s)
"""


def _legacy_prediction_writes_allowed(connection):
    return connection.execute(
        "SELECT to_regclass('public.nba_schedule_readiness') IS NULL AS allowed"
    ).fetchone()["allowed"]


def save_predictions(rows):
    """Insert pregame predictions; returns the number newly saved.

    Each row commits on its own, so a duplicate game (same game ID, same
    matchup, or already present as a recovered prediction) is skipped without
    affecting the others.
    """
    from nba_predictions import _valid_prediction

    eligible = []
    for params in rows:
        if len(params) != 14:
            raise ValueError("Prediction row must contain 14 fields.")
        game = {
            "home_team_id": params[3], "home_team": params[4],
            "away_team_id": params[5], "away_team": params[6],
            "predicted_winner": params[7],
        }
        if not _valid_prediction(game):
            logger.warning("Not saving invalid matchup %s", params[0])
            continue
        eligible.append(params)
    if not eligible:
        return 0

    saved = 0
    try:
        with connect() as connection:
            if not _legacy_prediction_writes_allowed(connection):
                return 0
            for params in eligible:
                try:
                    with connection.transaction():
                        saved += connection.execute(INSERT_SQL, params).rowcount
                except errors.RaiseException as error:
                    if DUPLICATE_MESSAGE not in str(error):
                        raise
                    logger.info("Skipped duplicate game %s.", params[0])
    except psycopg.Error as error:
        _fail(error)
    return saved


def record_results(actual_winners, completed_at=None, *, detailed=False):
    """Record winners of confirmed-final games; returns rows updated.

    The database allows a result only on an unresolved row, only for one of its
    two teams, and only at least 90 minutes after tipoff.
    """
    outcomes = {}
    try:
        with connect() as connection:
            if not _legacy_prediction_writes_allowed(connection):
                return {game_id: "write_rejected" for game_id in actual_winners} if detailed else 0
            for game_id, winner_id in actual_winners.items():
                params = (str(winner_id), completed_at, str(game_id),
                          str(winner_id), str(winner_id))
                try:
                    with connection.transaction():
                        changed = connection.execute(RESULT_SQL, params).rowcount
                        state = "settled" if changed else "write_rejected"
                        if detailed and not changed:
                            existing = connection.execute(
                                "SELECT actual_winner, home_team_id, away_team_id "
                                "FROM public.predictions WHERE game_id = %s", (str(game_id),)
                            ).fetchone()
                            if existing is None:
                                state = "missing_prediction"
                            elif existing.get("actual_winner"):
                                state = ("already_settled" if existing["actual_winner"] == str(winner_id)
                                         else "settled_conflict")
                            elif str(winner_id) not in (existing["home_team_id"], existing["away_team_id"]):
                                state = "team_mismatch"
                        outcomes[game_id] = state
                except errors.CheckViolation:
                    logger.warning("Result for game %s rejected by a database guard.", game_id)
                    outcomes[game_id] = "write_rejected"
    except psycopg.Error as error:
        _fail(error)
    return outcomes if detailed else sum(state == "settled" for state in outcomes.values())


def _plain(value):
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def read_schedule_day(day):
    """Read canonical display rows and their independently verified date coverage."""
    from verified_player_stats import boundary

    with connect() as connection, connection.transaction():
        connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        evidence = connection.execute(
            "SELECT ready,verified_at FROM public.nba_schedule_coverage WHERE game_date=%s", (day,),
        ).fetchone()
        rows = connection.execute(
            "SELECT game_id,tipoff_utc,status,home_team_id,away_team_id,home_score,away_score "
            "FROM public.nba_games WHERE tipoff_utc >= %s AND tipoff_utc < %s ORDER BY tipoff_utc",
            (boundary(day), boundary(day + timedelta(days=1))),
        ).fetchall()
    return rows, evidence


def read_worker_run():
    """Latest coordinated run and its persisted readiness by stage."""
    with connect() as connection:
        connection.read_only = True
        return connection.execute(
            "SELECT started_at,finished_at,state,stages FROM public.nba_worker_runs "
            "ORDER BY started_at DESC LIMIT 1"
        ).fetchone()


def read_history():
    """Unified history (saved pregame + recovered), newest first."""
    try:
        with connect() as connection:
            # Existing migration-01 deployments can still read their history during upgrade.
            display = connection.execute(
                "SELECT to_regclass('public.prediction_history_display') IS NOT NULL AS installed"
            ).fetchone()["installed"]
            query = (
                "SELECT * FROM public.prediction_history_display ORDER BY created_at DESC" if display
                else "SELECT * FROM public.prediction_history_all ORDER BY created_at DESC"
            )
            rows = connection.execute(query).fetchall()
    except psycopg.Error as error:
        _fail(error)
    if not rows:
        return pd.DataFrame()
    return pd.DataFrame([{k: _plain(v) for k, v in row.items()} for row in rows])


def read_accuracy():
    """Cumulative totals from the unified accuracy view."""
    try:
        with connect() as connection:
            row = connection.execute("SELECT * FROM public.prediction_accuracy").fetchone()
    except psycopg.Error as error:
        _fail(error)
    return {k: _plain(v) for k, v in row.items()}


PENDING_SETTLEABLE_SQL = """
    SELECT game_id, game_date, tipoff_utc, home_team_id, home_team,
           away_team_id, away_team
    FROM public.predictions
    WHERE actual_winner IS NULL
      AND game_date >= COALESCE(%s::date, DATE '1900-01-01')
    ORDER BY game_date, tipoff_utc
"""

PENDING_ALL_SQL = """
    SELECT game_date, home_team, away_team
    FROM public.prediction_history_all
    WHERE actual_winner IS NULL
      AND game_date >= COALESCE(%s::date, DATE '1900-01-01')
    ORDER BY game_date
"""


PENDING_CANONICAL_SQL = """
    SELECT p.game_date, p.home_team, p.away_team, g.status AS disposition, g.tipoff_utc
    FROM public.nba_prediction_backlog p
    LEFT JOIN public.nba_games g ON g.game_id = p.game_id
      AND p.identity_verified AND (g.home_team_id, g.away_team_id) = (p.home_team_id, p.away_team_id)
    WHERE g.status IS DISTINCT FROM 'canceled'
      AND p.game_date >= COALESCE(%s::date, DATE '1900-01-01')
    ORDER BY p.game_date
"""


def _canonical_active(connection):
    exists = connection.execute(
        "SELECT to_regclass('public.nba_reconciliation_config') IS NOT NULL AS installed"
    ).fetchone()["installed"]
    return bool(exists and connection.execute(
        "SELECT enforce_canonical FROM public.nba_reconciliation_config"
    ).fetchone()["enforce_canonical"])


def canonical_settlement_active():
    """Detect an active database cutover using the existing application role."""
    try:
        with connect() as connection:
            connection.read_only = True
            return _canonical_active(connection)
    except psycopg.Error as error:
        _fail(error)


def read_pending(since=None, settleable_only=True):
    """Unresolved predictions, read-only; never changes any row.

    ``settleable_only`` limits the list to rows a result can be recorded for
    (public.predictions); otherwise recovered records are included too.
    """
    try:
        with connect() as connection:
            connection.read_only = True
            canonical = not settleable_only and _canonical_active(connection)
            sql = PENDING_CANONICAL_SQL if canonical else (
                PENDING_SETTLEABLE_SQL if settleable_only else PENDING_ALL_SQL
            )
            rows = connection.execute(sql, (since,)).fetchall()
    except psycopg.Error as error:
        _fail(error)
    if canonical:
        eastern = ZoneInfo("America/New_York")
        for row in rows:
            if row["tipoff_utc"] is not None:
                row["game_date"] = max(row["game_date"], row["tipoff_utc"].astimezone(eastern).date())
            del row["tipoff_utc"]
    return [{k: _plain(v) for k, v in row.items()} for row in rows]
