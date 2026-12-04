"""Read-only, secret-safe diagnosis of the PostgreSQL history connection.

Walks through the same path a real connection takes and reports the first
stage that fails, so "OperationalError" becomes one of: configuration, dns,
network, timeout, ssl_certificate, ssl_verification, username, authentication.

    config  -> settings are present and the CA certificate file parses
    dns     -> the host name resolves
    tcp     -> a TCP connection opens
    tls     -> the server accepts TLS and its certificate verifies (verify-full)
    login   -> db.connect() signs in and reads one view in a read-only session

Safety:
* TLS verification is never relaxed; the probe is as strict as the real client.
* Statements are SELECT-only inside a read-only session; nothing is written.
* Output carries no password (or its length), no connection string, no
  certificate text and no project reference. Raw driver messages are dropped.
"""
import re
import socket
import ssl
from pathlib import Path

import psycopg

import db

PROBE_TIMEOUT_SECONDS = 8
SSL_REQUEST = bytes([0, 0, 0, 8, 4, 210, 22, 47])  # Postgres SSLRequest packet
SAFE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,100}$")
POOLER_SUFFIXES = (".pooler.supabase.com", ".pooler.supabase.co")


def host_kind(host):
    host = (host or "").lower()
    if host.endswith(POOLER_SUFFIXES):
        return "pooler"
    if host.startswith("db.") and host.endswith((".supabase.co", ".supabase.com")):
        return "direct"
    return "other"


def _shown_host(host):
    """The host for display: direct hosts embed the project reference."""
    if host_kind(host) == "direct":
        return "db.<project-ref>." + host.split(".", 2)[2]
    return host if SAFE_NAME.match(host or "") else "<unusual characters>"


def inspect_certificate(path):
    """Return (ok, detail) without ever reporting certificate contents."""
    if path == "system":
        return True, "system trust store"
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return False, "the certificate file could not be read"
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    try:
        context.load_verify_locations(cafile=path)
    except (ssl.SSLError, OSError):
        loaded = 0
    else:
        loaded = len(context.get_ca_certs())
    if loaded:
        return True, f"{loaded} certificate(s) loaded"
    if "BEGIN CERTIFICATE" in text and text.strip().count("\n") < 2:
        return False, ("the certificate is on a single line; the original "
                       "line breaks were lost when it was pasted")
    return False, "no valid certificate could be parsed from it"


def _step(name, status, detail="", category=None):
    return {"name": name, "status": status, "detail": detail, "category": category}


def describe_settings(settings):
    """Non-secret facts about the configuration."""
    base, _, suffix = settings.user.partition(".")
    return {
        "host": _shown_host(settings.host),
        "host_kind": host_kind(settings.host),
        "port": settings.port,
        "database": settings.dbname if SAFE_NAME.match(settings.dbname) else "<unusual>",
        "user_role": base,
        "user_has_project_suffix": bool(suffix),
        "ssl": "verify-full",
    }


# --- network stages (module-level so tests can replace them) --------------------

def _resolve(host, port):
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def _open_tcp(address, timeout):
    family, _, _, _, sockaddr = address
    sock = socket.socket(family, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(sockaddr)
    except BaseException:
        sock.close()
        raise
    return sock


def _tls_context(cafile):
    """A verifying client context: certificate required, host name checked."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    # Python 3.13 adds strict X.509 checks libpq does not apply; keep the
    # verification itself but match the real client's leniency on those.
    context.verify_flags &= ~getattr(ssl, "VERIFY_X509_STRICT", 0)
    context.load_verify_locations(cafile=cafile)
    return context


def _tls_handshake(sock, host, cafile):
    sock.sendall(SSL_REQUEST)
    answer = sock.recv(1)
    if answer != b"S":
        raise ssl.SSLError("server does not support SSL")
    with _tls_context(cafile).wrap_socket(sock, server_hostname=host):
        pass


def _dns_stage(settings):
    try:
        infos = _resolve(settings.host, settings.port)
    except socket.gaierror:
        return None, _step("dns", "failed", "the host name did not resolve", "dns")
    if not infos:
        return None, _step("dns", "failed", "no addresses were returned", "dns")
    families = sorted({"IPv6" if i[0] == socket.AF_INET6 else "IPv4" for i in infos})
    detail = f"resolved ({', '.join(families)})"
    if families == ["IPv6"]:
        detail += "; IPv6 only, which GitHub-hosted runners cannot reach"
    # IPv4 first: hosted runners have no IPv6.
    return sorted(infos, key=lambda i: i[0] == socket.AF_INET6), _step("dns", "ok", detail)


def _tcp_stage(settings, addresses):
    seen = set()
    for address in addresses:
        try:
            return _open_tcp(address, PROBE_TIMEOUT_SECONDS), _step(
                "tcp", "ok", f"port {settings.port} accepted a connection")
        except socket.timeout:
            seen.add("timeout")
        except OSError:
            seen.add("network")
    category = "timeout" if seen == {"timeout"} else "network"
    return None, _step("tcp", "failed", db.CATEGORY_HINTS[category], category)


def _tls_stage(settings, sock):
    try:
        _tls_handshake(sock, settings.host, settings.sslrootcert)
        return _step("tls", "ok", "TLS established; certificate verified (verify-full)")
    except socket.timeout:
        return _step("tls", "failed", db.CATEGORY_HINTS["timeout"], "timeout")
    except ssl.SSLError:
        pem_problem = not inspect_certificate(settings.sslrootcert)[0]
        category = "ssl_certificate" if pem_problem else "ssl_verification"
        return _step("tls", "failed", db.CATEGORY_HINTS[category], category)
    except OSError:
        return _step("tls", "failed", db.CATEGORY_HINTS["network"], "network")
    finally:
        sock.close()


def _login_stage(settings, facts):
    try:
        connection = db.connect(settings)
    except db.HistoryUnavailable as error:
        category = error.category or "unknown"
        if category in ("authentication", "username") and (
                facts["host_kind"] == "pooler"
                and not facts["user_has_project_suffix"]):
            category = "username"
        return _step("login", "failed", db.CATEGORY_HINTS[category], category)
    try:
        with connection:
            connection.read_only = True
            role = connection.execute("SELECT current_user AS role").fetchone()
            connection.execute("SELECT * FROM public.prediction_accuracy").fetchone()
    except psycopg.Error as error:
        state = getattr(error, "sqlstate", None) or "unknown"
        return _step("login", "failed",
                     f"signed in, but the read-only query failed (SQLSTATE {state})",
                     "query")
    shown = role["role"] if role and SAFE_NAME.match(str(role["role"])) else "?"
    return _step("login", "ok", f"signed in as {shown}; read-only query succeeded")


def diagnose(environ=None, secrets=None):
    """Run every stage; returns {ok, category, hint, facts, steps}."""
    steps = []
    facts = {}
    try:
        settings = db.load_settings(environ, secrets={} if secrets is None else secrets)
    except db.HistoryUnavailable as error:
        category = error.category or "configuration"
        steps.append(_step("config", "failed", str(error), category))
        return _report(steps, facts)

    facts = describe_settings(settings)
    cert_ok, cert_detail = inspect_certificate(settings.sslrootcert)
    facts["certificate"] = cert_detail
    if not cert_ok:
        steps.append(_step("config", "failed", cert_detail, "ssl_certificate"))
        return _report(steps, facts)
    warning = ""
    if facts["host_kind"] == "pooler" and not facts["user_has_project_suffix"]:
        warning = ("the user has no .<project-ref> suffix, which the pooler "
                   "requires")
    if facts["host_kind"] == "direct":
        warning = ("a direct host is IPv6-only; use the pooler host on "
                   "GitHub-hosted runners")
    steps.append(_step("config", "warning" if warning else "ok",
                       warning or "settings present; certificate parsed",
                       None))

    addresses, step = _dns_stage(settings)
    steps.append(step)
    if addresses is None:
        return _report(steps, facts)

    sock, step = _tcp_stage(settings, addresses)
    steps.append(step)
    if sock is None:
        return _report(steps, facts)

    tls_step = _tls_stage(settings, sock)
    steps.append(tls_step)

    login = _login_stage(settings, facts)
    steps.append(login)
    if login["status"] == "ok" and tls_step["status"] == "failed":
        tls_step["status"] = "warning"
        tls_step["detail"] += " (the real client connected, so the probe was stricter)"
        tls_step["category"] = None
    return _report(steps, facts)


STAGE_ORDER = ("config", "dns", "tcp", "tls", "login")


def _report(steps, facts):
    failed = next((s for s in steps if s["status"] == "failed"), None)
    category = failed["category"] if failed else None
    done = {s["name"] for s in steps}
    steps = steps + [_step(name, "skipped", "not reached")
                     for name in STAGE_ORDER if name not in done]
    steps.sort(key=lambda s: STAGE_ORDER.index(s["name"]))
    # A config failure never reached the network, so its own message is the
    # accurate hint; the category hints describe network-stage failures.
    hint = ""
    if failed:
        hint = failed["detail"] if failed["name"] == "config" else db.CATEGORY_HINTS.get(
            category, "")
    return {
        "ok": failed is None,
        "category": category,
        "hint": hint,
        "facts": facts,
        "steps": steps,
    }


def render(report):
    lines = ["Database connection diagnosis (read-only)"]
    facts = report["facts"]
    if facts:
        lines.append(
            f"  Target: {facts['host']} ({facts['host_kind']}), port {facts['port']}, "
            f"database {facts['database']}")
        lines.append(
            f"  User role: {facts['user_role']}; project suffix present: "
            f"{'yes' if facts['user_has_project_suffix'] else 'no'}; "
            f"TLS: {facts['ssl']}")
        lines.append(f"  CA certificate: {facts['certificate']}")
    marks = {"ok": "OK  ", "failed": "FAIL", "warning": "WARN", "skipped": "SKIP"}
    for step in report["steps"]:
        lines.append(f"  [{marks[step['status']]}] {step['name']}: {step['detail']}")
    if report["ok"]:
        lines.append("  Result: connection works.")
    else:
        lines.append(f"  Result: FAILED ({report['category']}). {report['hint']}")
    return "\n".join(lines)
