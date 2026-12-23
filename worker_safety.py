"""Fail closed at the scheduled entry point and check the cycle lease before writes."""
from contextlib import contextmanager
from contextvars import ContextVar
import hashlib
import re

PROJECT_HASH = "adbec30f76c407377a99105b8f78e2d66211ede163bee20b7deffe3e3c0d460b"
SWITCHES = ("SCHEDULED_WRITES", "COORDINATED_WORKERS", "CANONICAL_SETTLEMENT",
            "VERIFIED_PLAYER_STATS", "AUTOMATIC_PREDICTIONS")
_lease = ContextVar("coordinated_cycle", default=None)


def validate_monitor(url):
    # Only support the documented Healthchecks ping endpoint. Never follow redirects.
    if not re.fullmatch(r"https://hc-ping\.com/[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}/?", url):
        raise ValueError("Invalid heartbeat configuration")
    return url.rstrip("/")


def allow_schedule(env):
    if (env.get("GITHUB_EVENT_NAME") != "schedule"
            or env.get("GITHUB_REF") != "refs/heads/main"
            or env.get("GITHUB_REPOSITORY") != "Jimmygparrot/courtvision-pro"
            or env.get("GITHUB_RUN_ATTEMPT") != "1"
            or any(env.get("COURTVISION_" + key) != "true" for key in SWITCHES)):
        raise ValueError("Scheduled writes disabled")
    sha = env.get("COURTVISION_CODE_VERSION", "")
    if not re.fullmatch("[0-9a-f]{40}", sha) or sha != env.get("COURTVISION_WORKER_SHA"):
        raise ValueError("Unapproved worker revision")
    validate_monitor(env.get("COURTVISION_HEALTHCHECK_URL", ""))


def validate_target(settings):
    ref = settings.user.partition(".")[2]
    if (hashlib.sha256(ref.encode()).hexdigest() != PROJECT_HASH
            or settings.dbname != "postgres" or settings.port != 5432
            or not re.fullmatch(r"[a-z0-9-]+\.pooler\.supabase\.com", settings.host)):
        raise ValueError("Wrong database target")


class LeaseLost(RuntimeError):
    pass


@contextmanager
def lease(lock):
    """Bind the lock backend and transaction. A reconnect cannot inherit the lease."""
    identity = lock.execute("SELECT pg_backend_pid() AS pid, transaction_timestamp() AS stamp").fetchone()
    token = _lease.set((lock, identity))
    try:
        check_lease()
        yield
    finally:
        _lease.reset(token)


def check_lease():
    current = _lease.get()
    if current is None:
        return
    lock, expected = current
    row = lock.execute("""
        SELECT pg_backend_pid() AS pid, transaction_timestamp() AS stamp
        FROM pg_locks, (SELECT hashtextextended('courtvision:worker-cycle',0) AS key) k
        WHERE pid=pg_backend_pid() AND locktype='advisory' AND granted
          AND mode='ExclusiveLock' AND objsubid=1
          AND classid::bigint=((k.key >> 32) & 4294967295)
          AND objid::bigint=(k.key & 4294967295)
    """).fetchone()
    if row != expected:
        raise LeaseLost("Worker cycle lock lost")


def read_only(conn):
    """Force read-only even for code paths that switch psycopg to autocommit."""
    conn.autocommit = True
    conn.execute("SET SESSION CHARACTERISTICS AS TRANSACTION READ ONLY")
    conn.read_only = True
    if conn.execute("SHOW transaction_read_only").fetchone()["transaction_read_only"] != "on":
        raise ValueError("Read-only mode unavailable")
