"""Connection diagnostics: classification, staged diagnosis and secret safety.

No test opens a real connection; every network and database call is faked.
"""
import json
import re
import socket
import ssl
from pathlib import Path

import certifi
import psycopg
import pytest

import db
import db_diagnostics as dd
from scripts import diagnose_db_connection as cli

PASSWORD = "Sup3r-S3cret-pw!9"
PROJECT_REF = "abcdefghijklmnop"
POOLER = "aws-0-us-east-2.pooler.supabase.com"
REF20 = "abcdefghijklmnopqrst"  # same shape as a real 20-character project reference


def one_certificate():
    text = Path(certifi.where()).read_text(encoding="utf-8")
    start = text.index("-----BEGIN CERTIFICATE-----")
    end = text.index("-----END CERTIFICATE-----", start) + len("-----END CERTIFICATE-----")
    return text[start:end] + "\n"


@pytest.fixture
def cert_file(tmp_path):
    path = tmp_path / "ca.crt"
    path.write_text(one_certificate(), encoding="utf-8")
    return path


def env_for(cert, **overrides):
    env = {
        "COURTVISION_DB_HOST": POOLER,
        "COURTVISION_DB_USER": f"courtvision_app.{PROJECT_REF}",
        "COURTVISION_DB_PASSWORD": PASSWORD,
        "COURTVISION_DB_SSLROOTCERT": str(cert),
    }
    env.update(overrides)
    return {k: v for k, v in env.items() if v is not None}


# --- classification of real libpq / psycopg messages ------------------------------

CASES = [
    ("dns", psycopg.OperationalError(
        "failed to resolve host 'x.example': [Errno -2] Name or service not known")),
    ("dns", psycopg.OperationalError(
        "failed to resolve host 'x': [Errno 11001] getaddrinfo failed")),
    ("timeout", psycopg.errors.ConnectionTimeout("connection timeout expired")),
    ("network", psycopg.OperationalError(
        'connection failed: connection to server at "10.0.0.1", port 5432 failed: '
        "Connection refused\n\tIs the server running on that host?")),
    ("network", psycopg.OperationalError(
        'connection to server at "2600::1", port 5432 failed: Network is unreachable')),
    ("ssl_certificate", psycopg.OperationalError(
        'connection failed: connection to server at "1.2.3.4", port 5432 failed: could '
        'not read root certificate file "/tmp/c.crt": PEM lib')),
    ("ssl_certificate", psycopg.OperationalError(
        'could not read root certificate file "/tmp/c.crt": bad base64 decode')),
    ("ssl_verification", psycopg.OperationalError(
        'connection to server at "1.2.3.4", port 5432 failed: SSL error: '
        "certificate verify failed")),
    ("username", psycopg.OperationalError(
        "connection failed: FATAL:  Tenant or user not found")),
    ("username", psycopg.OperationalError(
        'connection failed: connection to server at "18.1.2.3", port 5432 failed: '
        "FATAL: (ENOIDENTIFIER) no tenant identifier provided (external_id or "
        "sni_hostname required)")),
    ("username", psycopg.OperationalError(
        'connection to server at "18.1.2.3", port 5432 failed: FATAL: (ENOTFOUND) '
        f"tenant/user courtvision_app.{PROJECT_REF} not found")),
    ("username", psycopg.OperationalError('FATAL:  role "nobody" does not exist')),
    ("authentication", psycopg.OperationalError(
        'FATAL:  password authentication failed for user "courtvision_app"')),
    ("unknown", psycopg.OperationalError("something unexpected happened")),
]


@pytest.mark.parametrize("expected,error", CASES)
def test_driver_errors_are_classified(expected, error):
    assert db.classify_connection_error(error) == expected


def test_a_non_role_message_containing_the_word_role_is_not_a_username_error():
    error = psycopg.OperationalError("the role of this server is unclear")
    assert db.classify_connection_error(error) == "unknown"


def test_sqlstate_28p01_means_bad_credentials():
    class Rejected(psycopg.OperationalError):
        sqlstate = "28P01"

    assert db.classify_connection_error(Rejected("rejected")) == "authentication"


# --- db.connect: category surfaced, raw message and secrets never ------------------

def settings_for(cert, **kw):
    return db.load_settings(env_for(cert, **kw), secrets={})


@pytest.mark.parametrize("expected,error", CASES)
def test_connect_reports_the_category_and_hides_the_raw_message(
        monkeypatch, cert_file, caplog, expected, error):
    raw = f'{error} password={PASSWORD} postgresql://u:{PASSWORD}@10.9.8.7/db'

    def fail(**kwargs):
        raise type(error)(raw)

    monkeypatch.setattr(db.psycopg, "connect", fail)
    with pytest.raises(db.HistoryUnavailable) as info:
        db.connect(settings_for(cert_file))

    shown = str(info.value) + caplog.text
    assert info.value.category == expected
    assert f"[{expected}]" in str(info.value)
    for secret in (PASSWORD, "10.9.8.7", "postgresql://", PROJECT_REF):
        assert secret not in shown


def test_connect_still_demands_verify_full(monkeypatch, cert_file):
    seen = {}

    def capture(**kwargs):
        seen.update(kwargs)
        raise psycopg.OperationalError("stop")

    monkeypatch.setattr(db.psycopg, "connect", capture)
    with pytest.raises(db.HistoryUnavailable):
        db.connect(settings_for(cert_file))

    assert seen["sslmode"] == "verify-full"
    assert seen["sslrootcert"] == str(cert_file)


def test_configuration_errors_carry_categories(tmp_path):
    with pytest.raises(db.HistoryUnavailable) as missing:
        db.load_settings({}, secrets={})
    assert missing.value.category == "configuration"
    with pytest.raises(db.HistoryUnavailable) as role:
        db.load_settings(env_for(tmp_path / "x", COURTVISION_DB_USER="postgres"),
                         secrets={})
    assert role.value.category == "username"
    with pytest.raises(db.HistoryUnavailable) as cert:
        db.load_settings(env_for(tmp_path / "missing.crt"), secrets={})
    assert cert.value.category == "ssl_certificate"


# --- the staged diagnosis -------------------------------------------------------------

class FakeConnection:
    def __init__(self, record):
        self.record = record
        self.read_only = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.record["closed"] = True

    def execute(self, sql, *args):
        self.record["statements"].append((sql, self.read_only))
        outer = self

        class Result:
            def fetchone(self):
                return {"role": "courtvision_app"}

        return Result()


@pytest.fixture
def healthy(monkeypatch):
    """Everything succeeds; returns a record of what was executed."""
    record = {"statements": [], "closed": False}
    monkeypatch.setattr(dd, "_resolve", lambda host, port: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.2.3.4", port))])

    class Sock:
        def close(self):
            record["sock_closed"] = True

    monkeypatch.setattr(dd, "_open_tcp", lambda address, timeout: Sock())
    monkeypatch.setattr(dd, "_tls_handshake", lambda sock, host, cafile: None)
    monkeypatch.setattr(db, "connect", lambda settings: FakeConnection(record))
    return record


def test_the_pooler_username_hint_points_at_the_host_first_and_the_format_second():
    hint = db.CATEGORY_HINTS["username"]

    assert "pooler host is wrong" in hint and "aws-0 or aws-1" in hint
    assert "courtvision_app.<project-ref>" in hint


# --- rejected user values: what is wrong, never the value -------------------------

@pytest.mark.parametrize("user,phrase", [
    (f"postgres.{REF20}", "role part is 'postgres'"),
    (f"service_role.{REF20}", "role part is 'service_role'"),
    (f"{REF20}.courtvision_app", "starts with what looks like a project reference"),
    (f'"courtvision_app.{REF20}"', "quotes, spaces or line breaks"),
    (f"courtvision_app.{REF20}\n", None),  # whitespace is stripped by settings
    (f"somebody.{REF20}", "role part is not courtvision_app"),
])
def test_a_wrong_user_is_explained_without_echoing_it(cert_file, user, phrase):
    env = env_for(cert_file, COURTVISION_DB_USER=user)
    if phrase is None:
        assert db.load_settings(env, secrets={}).user == f"courtvision_app.{REF20}"
        return
    with pytest.raises(db.HistoryUnavailable) as info:
        db.load_settings(env, secrets={})

    message = str(info.value)
    assert info.value.category == "username"
    assert "restricted 'courtvision_app' role" in message and phrase in message
    assert REF20 not in message and PASSWORD not in message


def test_the_restricted_role_rule_is_unchanged(cert_file):
    for user in ("postgres", f"postgres.{REF20}", "authenticator", "courtvision_app_admin"):
        with pytest.raises(db.HistoryUnavailable, match="restricted"):
            db.load_settings(env_for(cert_file, COURTVISION_DB_USER=user), secrets={})
    for user in ("courtvision_app", f"courtvision_app.{REF20}"):
        assert db.load_settings(env_for(cert_file, COURTVISION_DB_USER=user),
                                secrets={}).user == user


def test_a_rejected_user_is_reported_at_the_config_stage_with_its_own_hint(
        healthy, monkeypatch, cert_file):
    def forbidden(host, port):
        raise AssertionError("a rejected user must stop before any network use")

    monkeypatch.setattr(dd, "_resolve", forbidden)
    report = dd.diagnose(env_for(cert_file, COURTVISION_DB_USER=f"postgres.{REF20}"))
    text = dd.render(report)

    assert report["category"] == "username"
    assert report["steps"][0]["name"] == "config" and report["steps"][0]["status"] == "failed"
    assert "role part is 'postgres'" in report["hint"]
    assert "pooler host is wrong" not in report["hint"]  # it never reached the pooler
    assert REF20 not in text + json.dumps(report) and PASSWORD not in text


def test_a_pooler_rejection_after_tls_gets_the_host_hint(healthy, monkeypatch, cert_file):
    monkeypatch.setattr(db, "connect", lambda s: (_ for _ in ()).throw(
        db._unavailable("username")))
    report = dd.diagnose(env_for(cert_file))

    assert report["category"] == "username"
    assert "pooler host is wrong" in report["hint"]


@pytest.mark.parametrize("script", ["test_db_connection.ps1", "preview_settlement.ps1"])
def test_scripts_default_to_the_projects_pooler_and_keep_the_restricted_role(script):
    code = (Path(__file__).parent / "scripts" / script).read_text(encoding="utf-8")

    assert "$DbHost = 'aws-0-us-east-2.pooler.supabase.com'" in code
    assert "aws-1-us-east-1" not in code
    assert 'COURTVISION_DB_USER = "courtvision_app.$ProjectRef"' in code


def test_a_healthy_connection_passes_every_stage_and_stays_read_only(healthy, cert_file):
    report = dd.diagnose(env_for(cert_file))

    assert report["ok"] and report["category"] is None
    assert [s["status"] for s in report["steps"]] == ["ok"] * 5
    assert healthy["statements"] and all(
        sql.lstrip().upper().startswith("SELECT") and read_only
        for sql, read_only in healthy["statements"])
    assert healthy["closed"] and healthy["sock_closed"]


def test_dns_failure(healthy, monkeypatch, cert_file):
    def boom(host, port):
        raise socket.gaierror(-2, "Name or service not known")

    monkeypatch.setattr(dd, "_resolve", boom)
    report = dd.diagnose(env_for(cert_file))

    assert report["category"] == "dns"
    assert [s["status"] for s in report["steps"]][2:] == ["skipped"] * 3
    assert healthy["statements"] == []


def test_connection_refused_is_a_network_failure(healthy, monkeypatch, cert_file):
    def refuse(address, timeout):
        raise ConnectionRefusedError()

    monkeypatch.setattr(dd, "_open_tcp", refuse)
    report = dd.diagnose(env_for(cert_file))

    assert report["category"] == "network"
    assert healthy["statements"] == []


def test_an_unreachable_ipv6_only_host_is_a_network_failure(healthy, monkeypatch, cert_file):
    monkeypatch.setattr(dd, "_resolve", lambda host, port: [
        (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2600::1", port, 0, 0))])

    def unreachable(address, timeout):
        raise OSError(101, "Network is unreachable")

    monkeypatch.setattr(dd, "_open_tcp", unreachable)
    report = dd.diagnose(env_for(cert_file, COURTVISION_DB_HOST=f"db.{PROJECT_REF}.supabase.co"))

    assert report["category"] == "network"
    dns = next(s for s in report["steps"] if s["name"] == "dns")
    assert "IPv6 only" in dns["detail"]
    assert PROJECT_REF not in dd.render(report)


def test_tcp_timeout(healthy, monkeypatch, cert_file):
    def slow(address, timeout):
        raise socket.timeout()

    monkeypatch.setattr(dd, "_open_tcp", slow)

    assert dd.diagnose(env_for(cert_file))["category"] == "timeout"


def test_untrusted_server_certificate_is_an_ssl_verification_failure(
        healthy, monkeypatch, cert_file):
    def untrusted(sock, host, cafile):
        raise ssl.SSLCertVerificationError("certificate verify failed")

    monkeypatch.setattr(dd, "_tls_handshake", untrusted)
    monkeypatch.setattr(db, "connect", lambda s: (_ for _ in ()).throw(
        db._unavailable("ssl_verification")))
    report = dd.diagnose(env_for(cert_file))

    assert report["category"] == "ssl_verification"
    assert not report["ok"]


def test_a_probe_stricter_than_the_client_is_only_a_warning(
        healthy, monkeypatch, cert_file):
    def untrusted(sock, host, cafile):
        raise ssl.SSLError("odd")

    monkeypatch.setattr(dd, "_tls_handshake", untrusted)
    report = dd.diagnose(env_for(cert_file))

    assert report["ok"]
    assert next(s for s in report["steps"] if s["name"] == "tls")["status"] == "warning"


def test_an_unreadable_certificate_is_reported_before_any_network_use(
        healthy, monkeypatch, tmp_path):
    bad = tmp_path / "ca.crt"
    bad.write_text("-----BEGIN CERTIFICATE-----\nnot-a-certificate\n-----END CERTIFICATE-----\n")

    def forbidden(*args):
        raise AssertionError("no network before the certificate parses")

    monkeypatch.setattr(dd, "_resolve", forbidden)
    report = dd.diagnose(env_for(bad))

    assert report["category"] == "ssl_certificate"
    assert "not-a-certificate" not in dd.render(report)


def test_a_certificate_pasted_on_one_line_is_recognised(tmp_path):
    flat = tmp_path / "flat.crt"
    flat.write_text(" ".join(one_certificate().split("\n")), encoding="utf-8")

    ok, detail = dd.inspect_certificate(str(flat))

    assert not ok and "single line" in detail
    assert one_certificate().split("\n")[1] not in detail


def test_a_good_certificate_is_counted_not_shown(cert_file):
    ok, detail = dd.inspect_certificate(str(cert_file))

    assert ok and detail == "1 certificate(s) loaded"


def test_pooler_user_without_project_suffix_is_an_incorrect_username(
        healthy, monkeypatch, cert_file):
    monkeypatch.setattr(db, "connect", lambda s: (_ for _ in ()).throw(
        db._unavailable("authentication")))
    report = dd.diagnose(env_for(cert_file, COURTVISION_DB_USER="courtvision_app"))

    assert report["category"] == "username"
    config = next(s for s in report["steps"] if s["name"] == "config")
    assert config["status"] == "warning" and "suffix" in config["detail"]


def test_tenant_or_user_not_found_is_an_incorrect_username(healthy, monkeypatch, cert_file):
    monkeypatch.setattr(db, "connect", lambda s: (_ for _ in ()).throw(
        db._unavailable("username")))

    assert dd.diagnose(env_for(cert_file))["category"] == "username"


def test_rejected_password_is_an_authentication_failure(healthy, monkeypatch, cert_file):
    monkeypatch.setattr(db, "connect", lambda s: (_ for _ in ()).throw(
        db._unavailable("authentication")))

    assert dd.diagnose(env_for(cert_file))["category"] == "authentication"


def test_a_missing_setting_is_a_configuration_failure(cert_file):
    report = dd.diagnose(env_for(cert_file, COURTVISION_DB_PASSWORD=None))

    assert report["category"] == "configuration"
    assert "password" in report["steps"][0]["detail"]


def test_the_probe_context_verifies_certificate_and_host_name(cert_file):
    context = dd._tls_context(str(cert_file))

    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname is True


# --- secret safety -------------------------------------------------------------------

def _all_outputs(healthy, monkeypatch, cert_file, tmp_path):
    outputs = []
    scenarios = [
        None,
        ("dns", socket.gaierror(-2, f"{PASSWORD} {PROJECT_REF}")),
        ("login", db._unavailable("authentication")),
    ]
    for scenario in scenarios:
        if scenario and scenario[0] == "dns":
            monkeypatch.setattr(dd, "_resolve", lambda h, p, e=scenario[1]: (_ for _ in ()).throw(e))
        elif scenario:
            monkeypatch.setattr(db, "connect", lambda s, e=scenario[1]: (_ for _ in ()).throw(e))
        report = dd.diagnose(env_for(cert_file))
        outputs.append(dd.render(report) + json.dumps(report))
    return outputs


def test_no_secret_ever_appears_in_diagnostic_output(
        healthy, monkeypatch, cert_file, tmp_path):
    body = one_certificate().splitlines()[1]
    for text in _all_outputs(healthy, monkeypatch, cert_file, tmp_path):
        assert PASSWORD not in text
        assert str(len(PASSWORD)) + " char" not in text and "length" not in text.lower()
        assert PROJECT_REF not in text
        assert body not in text and "BEGIN CERTIFICATE" not in text
        assert not re.search(r"postgres(ql)?://|password=|user=|sslrootcert=", text, re.I)


def test_cli_writes_a_report_and_returns_a_failing_code(
        monkeypatch, cert_file, tmp_path, capsys):
    for key, value in env_for(cert_file, COURTVISION_DB_PASSWORD=None).items():
        monkeypatch.setenv(key, value)
    monkeypatch.delenv("COURTVISION_DB_PASSWORD", raising=False)
    target = tmp_path / "out" / "report.json"

    code = cli.main(["--json", str(target)])

    printed = capsys.readouterr().out
    assert code == 1
    assert "FAILED (configuration)" in printed
    assert json.loads(target.read_text())["category"] == "configuration"


def test_settlement_outcome_names_the_failure_category():
    import pandas as pd

    from scripts import settle_predictions as sp

    def pending(since):
        raise db._unavailable("dns")

    frame = pd.DataFrame({"GAME_ID": [], "TEAM_ID": [], "MATCHUP": [], "WL": []})
    frame.attrs.update(latest_game_date="2026-12-03", complete_through="2026-12-02")
    code, outcome = sp.run(False, load=lambda: frame, read=pending, env={})

    assert code == sp.EXIT_ERROR
    assert outcome["error_category"] == "dns"
    assert "[dns]" in outcome["error"]
